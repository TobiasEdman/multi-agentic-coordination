"""Composite Phase 2--4 coordination and approval backend.

The transport service authenticates a bearer credential and injects the
reserved ``_authenticated_actor`` and ``_service_policy_evidence`` objects.
This backend deliberately never reconstructs an :class:`AgentIdentity` from
ordinary request fields.  Persistent constitutional provenance comes from the
service-owned principal catalogue; live session and credential bindings come
only from current coordination state.  Worker operations additionally require
the exact accepted assignment scope, with an explicit fail-closed transition
when a stopped worker session is rebound.

The implementation is storage-neutral.  ``export_state`` is JSON serializable
so a service adapter can persist the complete snapshot transactionally (for
example in PostgreSQL) without giving this module database or network access.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import secrets
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field as dataclass_field, fields, is_dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Protocol

from agentic_task.attestation import (
    SIGNED_ATTESTATION_FIELDS,
    WorkerAttestationBinding,
)
from agentic_task.assignment_delivery import (
    AssignmentDeliveryError,
    AssignmentObligations,
    delivery_payload as assignment_delivery_payload,
)
from agentic_task.active_binding_contract import (
    ACTIVE_BINDING_BASE_FIELDS,
    ACTIVE_BINDING_SCHEMA_VERSION,
    ACTIVE_BINDING_SIGNATURE_ALGORITHM,
    active_binding_sha256,
    active_binding_signed_payload,
)
from agentic_task.claim_authority import (
    ClaimAuthorityError,
    canonical_claim_authority,
    claim_authority_digest,
    claim_authority_json,
)
from agentic_task.approval import (
    AdjudicationDecision,
    AgentIdentity,
    ApprovalEngine,
    ApprovalError,
    Assignment,
    AssignmentPurpose,
    ConstitutionalIdentity,
    EvidenceStatus,
    MonitorSignal,
    ReviewFinding,
    RiskTier,
    Role,
    Submission,
    SubmissionRequest,
    SubmissionState,
    Verdict,
    WorkerVerification,
    classify_risk,
)
from agentic_task.backend import PROTOCOL_VERSION
from agentic_task.coordination import InMemoryCoordinationBackend
from agentic_task.delivery import (
    DeliveryError,
    DeliveryGateway,
    DurableDeliveryOutbox,
    validate_delivery_request,
)
from agentic_task.governance_policy import normalize_remote
from agentic_task.record_policy import SECRET_IDENTITY_KEYS
from agentic_task.goal_contract import (
    GoalContractError,
    canonical_goal,
    canonical_json,
    goal_digest,
    validate_escalations,
    validate_goal_scope,
)
from agentic_task.reviewer_policy import (
    REVIEWER_SYSTEM_POLICY_SHA256,
    REVIEWER_SYSTEM_POLICY_VERSION,
)


JsonObject = dict[str, Any]
Clock = Callable[[], datetime]
NonceSource = Callable[[], bytes]

_CANONICAL_ROLES = frozenset(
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
_PHASE_2_OPERATIONS = (
    "start_session",
    "heartbeat",
    "stop_session",
    "claim",
    "authorize_write",
    "renew",
    "release",
    "takeover",
    "send_message",
    "read_messages",
    "create_handoff",
)
_GOVERNANCE_OPERATIONS = (
    "record_host_evidence",
    "register_active_binding",
    "revoke_active_binding",
    "submit_change",
    "record_review",
    "adjudicate",
    "authorize_merge",
    "record_merge",
    "authorize_revert",
    "assignment_accept",
    "request_delivery",
    "submit_delivery",
    "observe_delivery",
    "acknowledge_delivery",
    "retry_delivery",
)
_EXTENSION_OPERATIONS = (
    "acceptance_snapshot",
    "assignment_next",
    "assignment_accept",
    "approval_status",
    "read_deliveries",
)
_RETRIABLE_GOVERNANCE_ERRORS = frozenset({"verification_pending"})
_RETRIABLE_RECORD_MERGE_ERRORS = frozenset({"git_host_unavailable"})
_MERGE_EFFECT_AUTHORIZATION_FIELDS = (
    "submission_id",
    "assignment_id",
    "head_sha",
    "target_sha",
    "prospective_merge_sha",
    "candidate_id",
    "prospective_tree_sha",
    "staging_ref",
    "goal_sha256",
    "policy_version",
    "policy_commit",
    "policy_hash",
    "required_ci_sha256",
    "required_check_apps",
    "successful_check_results",
    "autonomous",
    "pull_request_number",
    "pull_request_node_id",
    "reviewer_system_policy_version",
    "reviewer_system_policy_sha256",
    "task_id",
    "submission_kind",
    "coordination_metadata_paths",
    "claim_authority_sha256",
    "issued_at",
    "expires_at",
)
_TOP_LEVEL_ACTOR_BINDINGS = frozenset(
    {
        "agent_principal_id",
        "human_principal_id",
        "delegation_root_id",
        "session_id",
        "credential_id",
    }
)
_UNTRUSTED_IDENTITY_KEYS = frozenset(
    {
        "acting",
        "actor",
        "adjudicator",
        "agent_identity",
        "identity",
        "integrator",
        "monitor",
        "principal_id",
        "proposer",
        "reviewer",
        "rollback_proposer",
        "roles",
    }
)
_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_HASH_RE = re.compile(r"[0-9a-f]{64}\Z")
# One observation per host per physical run; two hosts per run. 32 lets a session
# serve many runs while keeping the append-only audit bounded well under the
# audit_query cap that capture_service treats as a truncated history.
_MAX_HOST_EVIDENCE_PER_SESSION = 32
_EVIDENCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_ACTIVE_BINDING_READ_TOOLS = frozenset({"Read", "Glob", "Grep", "view_image", "update_plan"})
_FORBIDDEN_RECORD_KEYS = SECRET_IDENTITY_KEYS
_COMMON_REQUEST_FIELDS = frozenset(
    {
        "protocol_version",
        "request_id",
        "idempotency_key",
        "organization_id",
        "project_id",
        "agent_principal_id",
        "human_principal_id",
        "delegation_root_id",
        "session_id",
        "credential_id",
        "credential_submission_id",
        "credential_assignment_id",
        "_authenticated_actor",
        "_service_policy_evidence",
    }
)
_REQUEST_FIELDS: Mapping[str, frozenset[str]] = {
    "heartbeat": frozenset({
        "clone_id", "worktree_id", "runtime", "model", "roles", "require_session_binding",
    }),
    "record_host_evidence": frozenset({
        "run_id", "host_id", "observation_sha256", "captured_at",
    }),
    "acceptance_snapshot": frozenset({"submission_id", "limit"}),
    "register_active_binding": frozenset({"binding"}),
    "revoke_active_binding": frozenset({"active_binding_id", "active_binding_sha256"}),
    "request_delivery": frozenset({"delivery_kind", "receiver", "payload"}),
    "submit_delivery": frozenset({"delivery_id", "delivery_signature"}),
    "observe_delivery": frozenset({"delivery_id", "delivery_signature"}),
    "acknowledge_delivery": frozenset({"delivery_id", "delivery_signature"}),
    "retry_delivery": frozenset({"delivery_id", "delivery_signature"}),
    "read_deliveries": frozenset({
        "limit", "after_event_id", "recover_previous_sessions", "assignment_delivery",
    }),
    "submit_change": frozenset(
        {
            "organization_id",
            "task_id",
            "handoff_id",
            "fencing_token",
            "head_sha",
            "base_sha",
            "target_branch",
            "target_sha",
            "policy_version",
            "paths",
            "code_actor_principal_ids",
            "deterministic_checks_passed",
            "verification_evidence",
            "revision_of_submission_id",
            "revert_of_submission_id",
            "merge_id",
            "assignment_id",
            "reason",
            "goal_acknowledgement",
            "goal_challenge_id",
            "submission_kind",
            "action",
        }
    ),
    "record_review": frozenset(
        {
            "submission_id",
            "assignment_id",
            "head_sha",
            "verdict",
            "findings",
            "checks",
            "review_evidence",
            "limitations",
            "worker_verification",
            "goal_acknowledgement",
            "escalation_reasons",
        }
    ),
    "adjudicate": frozenset(
        {
            "action",
            "submission_id",
            "assignment_id",
            "head_sha",
            "decisions",
            "disputed_finding_ids",
            "counterevidence",
        }
    ),
    "authorize_merge": frozenset(
        {
            "submission_id",
            "assignment_id",
            "head_sha",
            "target_sha",
            "approved",
            "worker_verification",
        }
    ),
    "record_merge": frozenset(
        {
            "submission_id",
            "assignment_id",
            "authorization_id",
        }
    ),
    "authorize_revert": frozenset({"submission_id", "assignment_id", "signal"}),
    "assignment_next": frozenset({
        "submission_id", "role", "include_accepted", "resume_merge", "delivery_id", "delivery_signature",
    }),
    "assignment_accept": frozenset({
        "submission_id", "assignment_id", "resume_merge", "delivery_id", "delivery_signature",
    }),
    "approval_status": frozenset({"submission_id"}),
}


@dataclass(frozen=True)
class IssuedAssignmentCredential:
    """Opaque scoped credential returned by a service-owned issuer."""

    token: str
    credential_id: str
    expires_at: datetime


AssignmentCredentialIssuer = Callable[
    [Assignment, AgentIdentity, datetime], IssuedAssignmentCredential
]


@dataclass(frozen=True)
class SubmissionVerificationRequest:
    """Exact immutable Git/policy binding presented to a trusted verifier."""

    organization_id: str
    repository_id: str
    task_id: str
    target_branch: str
    head_sha: str
    base_sha: str
    target_sha: str
    policy_version: str
    policy_commit: str
    policy_hash: str
    claim_authority: Mapping[str, Any] | None = None
    submission_kind: str = "implementation"


@dataclass(frozen=True)
class VerifiedSubmissionEvidence:
    """Service-derived submission facts; never reconstructed from client hints."""

    organization_id: str
    repository_id: str
    task_id: str
    target_branch: str
    head_sha: str
    base_sha: str
    target_sha: str
    policy_version: str
    changed_paths: tuple[str, ...]
    deterministic_checks_passed: bool
    verification_evidence: Mapping[str, Any]
    goal_contract: Mapping[str, Any] | None = None
    required_checks: tuple[tuple[str, str], ...] = ()
    check_results: tuple[tuple[str, str, str, str], ...] = ()
    escalation_reasons: tuple[str, ...] = ()
    pull_request_number: int | None = None
    pull_request_node_id: str | None = None
    coordination_metadata_paths: tuple[str, ...] = ()
    claim_authority: Mapping[str, Any] | None = None
    submission_kind: str = "implementation"


class SubmissionVerificationGateway(Protocol):
    """Fail-closed boundary that derives paths and checks from the Git host."""

    def verify_submission(
        self, request: SubmissionVerificationRequest
    ) -> VerifiedSubmissionEvidence: ...


class WorkerAttestationVerifier(Protocol):
    """Verify policy-pinned evidence produced outside the service process."""

    def verify(
        self,
        attestation: Mapping[str, Any],
        binding: WorkerAttestationBinding,
    ) -> bool: ...


@dataclass(frozen=True)
class MergeCandidateRequest:
    candidate_id: str
    repository_id: str
    target_branch: str
    head_sha: str
    target_sha: str
    policy_version: str
    policy_commit: str
    policy_hash: str


@dataclass(frozen=True)
class VerifiedMergeCandidate:
    candidate_id: str
    repository_id: str
    target_branch: str
    head_sha: str
    target_sha: str
    prospective_merge_sha: str
    prospective_tree_sha: str
    staging_ref: str
    checks: tuple[str, ...]
    evidence: tuple[str, ...]
    check_app_ids: tuple[tuple[str, str], ...] = ()
    check_results: tuple[tuple[str, str, str, str], ...] = ()


@dataclass(frozen=True)
class MergeExecutionRequest:
    candidate_id: str
    repository_id: str
    target_branch: str
    head_sha: str
    target_sha: str
    prospective_merge_sha: str
    prospective_tree_sha: str
    staging_ref: str
    authorization_id: str
    goal_sha256: str
    policy_version: str
    policy_commit: str
    policy_hash: str
    required_ci_sha256: str
    required_check_apps: tuple[tuple[str, str], ...]
    successful_check_results: tuple[tuple[str, str, str, str], ...]
    pull_request_number: int
    pull_request_node_id: str
    reviewer_system_policy_version: str
    reviewer_system_policy_sha256: str
    task_id: str
    coordination_metadata_paths: tuple[str, ...]
    claim_authority: Mapping[str, Any]
    claim_authority_sha256: str
    submission_kind: str = "implementation"
    pre_cas_guard: Callable[[], None] | None = dataclass_field(
        default=None, compare=False, repr=False
    )


@dataclass(frozen=True)
class MergeExecutionResult:
    observed_head_sha: str
    observed_target_sha: str
    merge_commit_sha: str
    goal_sha256: str
    policy_commit: str
    policy_hash: str
    required_ci_sha256: str
    required_check_apps: tuple[tuple[str, str], ...]
    successful_check_results: tuple[tuple[str, str, str, str], ...]
    pull_request_number: int
    pull_request_node_id: str
    reviewer_system_policy_version: str
    reviewer_system_policy_sha256: str
    task_id: str
    coordination_metadata_paths: tuple[str, ...]
    claim_authority_sha256: str
    submission_kind: str = "implementation"


@dataclass(frozen=True)
class MonitorVerificationRequest:
    """Immutable post-merge subject assembled only from service state."""

    organization_id: str
    project_id: str
    submission_id: str
    merge_id: str
    target_branch: str
    previous_target_sha: str
    head_sha: str
    merge_commit_sha: str
    policy_version: str
    policy_commit: str
    policy_hash: str
    claimed_signal: MonitorSignal


@dataclass(frozen=True)
class VerifiedMonitorSignal:
    """Trusted minimized post-merge observation returned by the gateway."""

    organization_id: str
    project_id: str
    submission_id: str
    merge_id: str
    target_branch: str
    previous_target_sha: str
    head_sha: str
    merge_commit_sha: str
    policy_version: str
    policy_commit: str
    policy_hash: str
    signal: MonitorSignal
    evidence: tuple[str, ...]


class MonitorSignalGateway(Protocol):
    """Trusted service-owned boundary for deterministic post-merge signals."""

    def verify_monitor_signal(
        self, request: MonitorVerificationRequest
    ) -> VerifiedMonitorSignal: ...


class Phase4MergeGateway(Protocol):
    """Narrow service-owned Git-host boundary; agents never receive its credential."""

    def construct_candidate(self, request: MergeCandidateRequest) -> VerifiedMergeCandidate: ...

    def verify_candidate(self, candidate: VerifiedMergeCandidate) -> VerifiedMergeCandidate: ...

    def publish_worker_verification(
        self,
        candidate: VerifiedMergeCandidate,
        verification: WorkerVerification,
    ) -> bool: ...

    def merge(self, request: MergeExecutionRequest) -> MergeExecutionResult: ...


class TargetMovedError(RuntimeError):
    """Typed trusted-gateway observation of a changed protected target."""

    def __init__(self, observed_target_sha: str) -> None:
        if not isinstance(observed_target_sha, str) or not _SHA_RE.fullmatch(
            observed_target_sha.lower()
        ):
            raise ApprovalError(
                "invalid_git_host_result", "Git-host returned an invalid target SHA"
            )
        self.observed_target_sha = observed_target_sha.lower()
        super().__init__("target_moved")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _error(code: str, message: str, **details: Any) -> JsonObject:
    return {"ok": False, "error": {"code": code, "message": message, "details": details}}


def _jsonable(value: Any) -> Any:
    """Convert frozen domain records to the service's JSON response shape."""

    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return _timestamp(value)
    if is_dataclass(value):
        return {item.name: _jsonable(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_jsonable(item) for item in value]
    return value


def _required_string(request: Mapping[str, Any], name: str) -> str:
    value = request.get(name)
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ApprovalError("invalid_request", f"{name} must be a non-empty normalized string")
    return value


def _string_sequence(
    request: Mapping[str, Any],
    name: str,
    *,
    required: bool = False,
) -> tuple[str, ...]:
    raw = request.get(name)
    if raw is None and not required:
        return ()
    if (
        not isinstance(raw, list)
        or (required and not raw)
        or not all(isinstance(item, str) and item.strip() and item == item.strip() for item in raw)
    ):
        qualifier = "non-empty " if required else ""
        raise ApprovalError("invalid_request", f"{name} must be a {qualifier}string list")
    return tuple(raw)


def _full_sha(request: Mapping[str, Any], name: str) -> str:
    value = _required_string(request, name).lower()
    if not _SHA_RE.fullmatch(value):
        raise ApprovalError("invalid_sha", f"{name} must be a full 40- or 64-digit hex SHA")
    return value


def _find_forbidden_identity_key(value: Any, *, depth: int = 0) -> str | None:
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key)
            if depth == 0 and key in _TOP_LEVEL_ACTOR_BINDINGS:
                continue
            if depth == 0 and key in {"_authenticated_actor", "_service_policy_evidence"}:
                continue
            if key in _UNTRUSTED_IDENTITY_KEYS or (depth > 0 and key in _TOP_LEVEL_ACTOR_BINDINGS):
                return key
            found = _find_forbidden_identity_key(nested, depth=depth + 1)
            if found:
                return found
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for nested in value:
            found = _find_forbidden_identity_key(nested, depth=depth + 1)
            if found:
                return found
    return None


def _find_forbidden_record_key(value: Any) -> str | None:
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key).strip().lower()
            if key in _FORBIDDEN_RECORD_KEYS:
                return key
            found = _find_forbidden_record_key(nested)
            if found:
                return found
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for nested in value:
            found = _find_forbidden_record_key(nested)
            if found:
                return found
    return None


class GovernanceCoordinationBackend:
    """Compose live coordination authority with the autonomous approval engine."""

    STATE_VERSION = "2"

    def __init__(
        self,
        coordination: InMemoryCoordinationBackend,
        approval: ApprovalEngine,
        *,
        principal_catalog: Mapping[str, AgentIdentity | ConstitutionalIdentity],
        clock: Clock | None = None,
        assignment_credential_issuer: AssignmentCredentialIssuer | None = None,
        submission_verification_gateway: SubmissionVerificationGateway | None = None,
        merge_gateway: Phase4MergeGateway | None = None,
        monitor_signal_gateway: MonitorSignalGateway | None = None,
        worker_attestation_verifier: WorkerAttestationVerifier | None = None,
        active_binding_signing_key: bytes | None = None,
        active_binding_signing_key_id: str | None = None,
        active_binding_ttl_seconds: int = 24 * 60 * 60,
        delivery_gateway: DeliveryGateway | None = None,
        delivery_signing_key: bytes | None = None,
        delivery_signing_key_id: str | None = None,
        delivery_ttl_seconds: int = 24 * 60 * 60,
        delivery_max_failures: int = 5,
        delivery_retry_base_seconds: int = 5,
        autonomous_watcher_runtimes: Sequence[str] = ("claude", "codex"),
        autonomous_watcher_principals: Sequence[str] | None = None,
        watcher_credential_revoked: Callable[[str], bool] | None = None,
        watcher_credential_current: Callable[[Mapping[str, Any]], bool] | None = None,
        watcher_lease_seconds: int = 900,
        watcher_boot_id: str | None = None,
    ) -> None:
        configured = dict(principal_catalog)
        if any(key != identity.principal_id for key, identity in configured.items()):
            raise ValueError("principal catalog keys must equal the configured principal ID")
        coordination_state = coordination.export_state()
        registrations = coordination_state.get("identities", {})
        catalog: dict[str, ConstitutionalIdentity] = {}
        templates: dict[str, AgentIdentity] = {}
        for principal_id, configured_identity in configured.items():
            registered = (
                registrations.get(principal_id) if isinstance(registrations, Mapping) else None
            )
            if isinstance(configured_identity, ConstitutionalIdentity):
                constitutional = configured_identity
                # Constitutional-only deployments do not carry live material.
                # This inert template is used solely for historical code-actor
                # independence records and can never authenticate a request.
                template = configured_identity.bind(
                    session_id=f"constitutional:{principal_id}",
                    credential_id=f"constitutional:{principal_id}",
                )
            elif isinstance(configured_identity, AgentIdentity):
                if not isinstance(registered, Mapping):
                    raise ValueError(
                        "legacy AgentIdentity catalog entries require a coordination registration"
                    )
                roles = registered.get("roles")
                if not isinstance(roles, list) or not roles:
                    raise ValueError("coordination registration roles are malformed")
                constitutional = ConstitutionalIdentity.from_agent(
                    configured_identity,
                    roles=(str(role) for role in roles),
                )
                template = configured_identity
            else:  # pragma: no cover - protected by the public type contract
                raise TypeError("principal catalog values must be configured identities")
            if not isinstance(registered, Mapping):
                raise ValueError("constitutional principals require a coordination registration")
            registration_binding = {
                "delegation_root_id": constitutional.delegation_root_id,
                "device_id": constitutional.device_id,
            }
            if any(
                registered.get(field) != value for field, value in registration_binding.items()
            ) or set(registered.get("roles", ())) != set(constitutional.roles):
                raise ValueError(
                    "constitutional principal differs from its coordination registration"
                )
            catalog[principal_id] = constitutional
            templates[principal_id] = template
        self._coordination = coordination
        self._approval = approval
        self._principal_catalog = catalog
        self._principal_templates = templates
        self._clock = clock or _utc_now
        self._assignment_credential_issuer = assignment_credential_issuer
        self._submission_verification_gateway = submission_verification_gateway
        self._merge_gateway = merge_gateway
        self._monitor_signal_gateway = monitor_signal_gateway
        self._worker_attestation_verifier = worker_attestation_verifier
        if active_binding_signing_key is not None and len(active_binding_signing_key) < 32:
            raise ValueError("active binding signing key must contain at least 32 bytes")
        if active_binding_signing_key_id is not None and (
            not active_binding_signing_key_id
            or active_binding_signing_key_id != active_binding_signing_key_id.strip()
            or len(active_binding_signing_key_id) > 128
        ):
            raise ValueError("active binding signing key ID is malformed")
        self._active_binding_signing_key = active_binding_signing_key
        if (
            isinstance(active_binding_ttl_seconds, bool)
            or not isinstance(active_binding_ttl_seconds, int)
            or not 60 <= active_binding_ttl_seconds <= 24 * 60 * 60
        ):
            raise ValueError("active binding TTL must be between 60 seconds and 24 hours")
        self._active_binding_ttl_seconds = active_binding_ttl_seconds
        self._active_binding_signing_key_id = (
            active_binding_signing_key_id
            if active_binding_signing_key_id is not None
            else (
                "active-binding-hmac-sha256:"
                + hashlib.sha256(active_binding_signing_key).hexdigest()[:16]
                if active_binding_signing_key is not None
                else None
            )
        )
        self._delivery_outbox = DurableDeliveryOutbox(
            signing_key=(
                delivery_signing_key
                if delivery_signing_key is not None
                else active_binding_signing_key
            ),
            signing_key_id=delivery_signing_key_id,
            gateway=delivery_gateway,
            ttl_seconds=delivery_ttl_seconds,
            max_failures=delivery_max_failures,
            retry_base_seconds=delivery_retry_base_seconds,
        )
        watcher_runtimes = tuple(autonomous_watcher_runtimes)
        if any(
            not isinstance(runtime, str) or not runtime or runtime != runtime.strip()
            for runtime in watcher_runtimes
        ):
            raise ValueError("autonomous watcher runtimes are malformed")
        if (
            isinstance(watcher_lease_seconds, bool)
            or not isinstance(watcher_lease_seconds, int)
            or not 60 <= watcher_lease_seconds <= 24 * 60 * 60
        ):
            raise ValueError("watcher lease must be between 60 seconds and 24 hours")
        self._autonomous_watcher_runtimes = watcher_runtimes
        watcher_principals = tuple(
            sorted(catalog) if autonomous_watcher_principals is None
            else autonomous_watcher_principals
        )
        if (
            (autonomous_watcher_principals is not None and not watcher_principals)
            or any(not isinstance(item, str) or item not in catalog for item in watcher_principals)
            or len(set(watcher_principals)) != len(watcher_principals)
        ):
            raise ValueError("autonomous watcher principals must name distinct configured principals")
        self._autonomous_watcher_principals = watcher_principals
        self._watcher_credential_revoked = watcher_credential_revoked
        self._watcher_credential_current = watcher_credential_current
        self._watcher_lease_seconds = watcher_lease_seconds
        if watcher_boot_id is not None and (
            not isinstance(watcher_boot_id, str)
            or re.fullmatch(r"[0-9a-f]{32}", watcher_boot_id) is None
        ):
            raise ValueError("watcher boot ID must be 32 lowercase hexadecimal characters")
        # The service factory supplies a fresh ID at process startup and keeps
        # it across transaction-local backend reconstructions. Persist leases
        # with that ID so rollback is atomic, but never recover the trusted ID
        # from the snapshot: after a service restart every watcher must prove
        # itself with a fresh authenticated poll before autonomous merge.
        self._watcher_boot_id = watcher_boot_id or secrets.token_hex(16)
        self._watcher_polls: dict[str, JsonObject] = {}
        self._lock = threading.RLock()
        self._idempotency: dict[str, JsonObject] = {}
        self._submission_ids: list[str] = []
        self._assignment_obligations = AssignmentObligations()
        self._accepted_assignments: dict[str, JsonObject] = {}
        self._assignment_credentials: dict[str, JsonObject] = {}
        self._volatile_assignment_tokens: dict[str, str] = {}
        self._verification_evidence: dict[str, JsonObject] = {}
        self._review_worker_verifications: dict[str, JsonObject] = {}
        self._recorded_merges: dict[str, str] = {}
        self._latest_merges: dict[str, str] = {}
        self._merge_candidates: dict[str, JsonObject] = {}
        self._merge_authorizations: dict[str, JsonObject] = {}
        self._submission_challenges: dict[str, JsonObject] = {}
        self._terminal_goal_escalations: dict[str, JsonObject] = {}
        self._active_bindings: dict[str, JsonObject] = {}
        self._governance_audit: list[JsonObject] = []
        self._audit_counter = 0

    # -- Phase 2 administrative and runtime delegation ------------------

    def register_repository(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.register_repository(request)

    def register_clone(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.register_clone(request)

    def register_identity(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.register_identity(request)

    def revoke_credential(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.revoke_credential(request)

    def start_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.start_session(request)

    def heartbeat(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        expected_fields = ("clone_id", "worktree_id", "runtime", "model", "roles")
        mode = request.get("require_session_binding", False)
        if not isinstance(mode, bool):
            return self._response(_error("invalid_request", "session binding mode must be boolean"))
        if not mode and not any(field in request for field in expected_fields):
            # Explicitly advertised legacy contract: no binding receipt is issued.
            return self._coordination.heartbeat(request)
        with self._lock:
            try:
                if mode:
                    self._validate_request_fields("heartbeat", request)
                    if any(field not in request for field in (*expected_fields, "project_id")):
                        raise ApprovalError(
                            "session_binding_required", "heartbeat requires the complete session binding",
                        )
                _, session = self._trusted_actor_session({
                    key: value for key, value in request.items()
                    if key not in (*expected_fields, "require_session_binding")
                })
                for field in (*expected_fields, "project_id"):
                    if field not in request or request[field] != session.get(field):
                        raise ApprovalError(
                            "session_binding_mismatch",
                            "heartbeat session differs from the configured receiver binding",
                        )
                result = dict(self._coordination.heartbeat(request))
                if mode and result.get("ok") is True:
                    result["session_binding"] = {
                        "schema_version": "1", "request_id": request["request_id"],
                        **{field: session[field] for field in (
                            "project_id", "clone_id", "worktree_id", "runtime", "model", "roles",
                            "session_id", "credential_id", "agent_principal_id", "human_principal_id",
                            "delegation_root_id", "device_id", "started_at", "status",
                        )},
                        "expires_at": result["expires_at"], "server_time": result["server_time"],
                    }
                return result
            except ApprovalError as exc:
                return self._response(_error(exc.code, str(exc)))

    def heartbeat_view(
        self, coordination: InMemoryCoordinationBackend,
        assignment_credentials: Mapping[str, Any],
    ) -> "GovernanceCoordinationBackend":
        """Internal isolated view for heartbeat dispatch over indexed context.

        Only heartbeat may run on this view. Constitutional configuration is
        inherited from a fresh factory instance; live registration, revocation,
        session and assignment authority come from the current DB transaction.
        Heartbeat shares the normal validator and never accesses approval state.
        """
        view = copy.copy(self)
        view._lock = threading.RLock()
        view._coordination = coordination
        view._assignment_credentials = copy.deepcopy(dict(assignment_credentials))
        return view

    def record_host_evidence(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        """Bind one redacted host-observation digest to a live base session."""

        return self._mutate("record_host_evidence", request, self._record_host_evidence)

    def _record_host_evidence(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        claims = self._actor_claims(request)
        self._require_actor_role(claims, set(_CANONICAL_ROLES))
        _, session = self._trusted_actor_session(request)
        if actor.credential_id != session.get("credential_id") or any(
            field in request for field in ("credential_submission_id", "credential_assignment_id")
        ):
            raise ApprovalError(
                "base_session_credential_required",
                "host evidence requires the live base-session credential",
            )

        project_id = _required_string(request, "project_id")
        run_id = _required_string(request, "run_id")
        host_id = _required_string(request, "host_id")
        if _EVIDENCE_ID_RE.fullmatch(run_id) is None or _EVIDENCE_ID_RE.fullmatch(host_id) is None:
            raise ApprovalError(
                "invalid_request", "run_id and host_id must be bounded canonical identifiers"
            )
        observation_sha256 = _required_string(request, "observation_sha256")
        if (
            not observation_sha256.startswith("sha256:")
            or _HASH_RE.fullmatch(observation_sha256.removeprefix("sha256:")) is None
        ):
            raise ApprovalError(
                "invalid_request", "observation_sha256 must be a lowercase SHA-256 digest"
            )
        captured_at_text = _required_string(request, "captured_at")
        try:
            if not captured_at_text.endswith("Z"):
                raise ValueError("UTC required")
            captured_at = _parse_timestamp(captured_at_text)
            session_started_at = _parse_timestamp(str(session.get("started_at", "")))
        except (ValueError, OverflowError) as exc:
            raise ApprovalError(
                "invalid_request", "captured_at and the session start must be UTC timestamps"
            ) from exc
        if captured_at < session_started_at or captured_at > now:
            raise ApprovalError(
                "invalid_host_evidence_time",
                "host evidence must be captured during the authenticated session",
            )

        details = {
            "run_id": run_id,
            "host_id": host_id,
            "observation_sha256": observation_sha256,
            "captured_at": _timestamp(captured_at),
            "delegation_root_id": actor.delegation_root_id,
            "device_id": actor.device_id,
            "clone_id": session.get("clone_id"),
            "worktree_id": session.get("worktree_id"),
            "runtime": actor.runtime,
            "model": actor.model,
            "roles": sorted(str(role) for role in session.get("roles", ())),
            "credential_id": actor.credential_id,
        }
        if any(
            not isinstance(details[field], str) or not details[field]
            for field in ("clone_id", "worktree_id")
        ):
            raise ApprovalError(
                "session_identity_mismatch", "session lacks clone/worktree provenance"
            )
        # Bound how much immutable audit one authenticated session may append.
        # Without this, any canonical role can write one event per distinct
        # (run_id, host_id) without limit; once the project's audit exceeds the
        # query cap, capture_service reports a truncated history and physical
        # acceptance becomes unobtainable for that project, permanently, because
        # the audit is append-only. A physical run records one observation per
        # host, so this bound is far above legitimate use.
        recorded_by_session = sum(
            1
            for event in self._governance_audit
            if event.get("event_type") == "host_evidence.recorded"
            and event.get("project_id") == project_id
            and event.get("session_id") == actor.session_id
        )
        if recorded_by_session >= _MAX_HOST_EVIDENCE_PER_SESSION:
            raise ApprovalError(
                "host_evidence_quota_exhausted",
                "this session has recorded the maximum host-evidence entries for the project",
            )
        # Keyed by the recording principal as well, so a different principal
        # cannot take the (run_id, host_id) pair and leave the legitimate agent
        # permanently unable to record. The read path selects the record written
        # by the agent the bundle declares for that host.
        matching = [
            event
            for event in self._governance_audit
            if event.get("event_type") == "host_evidence.recorded"
            and event.get("project_id") == project_id
            and event.get("agent_principal_id") == actor.principal_id
            and isinstance(event.get("details"), Mapping)
            and event["details"].get("run_id") == run_id
            and event["details"].get("host_id") == host_id
        ]
        if len(matching) > 1:
            raise ApprovalError(
                "invalid_state", "multiple host-evidence records exist for one run and host"
            )
        if matching:
            event = matching[0]
            actor_binding = {
                "human_principal_id": claims.get("human_principal_id"),
                "agent_principal_id": actor.principal_id,
                "session_id": actor.session_id,
            }
            if event.get("details") != details or any(
                event.get(field) != value for field, value in actor_binding.items()
            ):
                raise ApprovalError(
                    "host_evidence_conflict",
                    "another authenticated record already owns this run and host",
                )
            return {"host_evidence": self._host_evidence_receipt(event)}

        self._audit("host_evidence.recorded", now, project_id, claims, details)
        return {"host_evidence": self._host_evidence_receipt(self._governance_audit[-1])}

    @staticmethod
    def _host_evidence_receipt(event: Mapping[str, Any]) -> JsonObject:
        details = event.get("details")
        if not isinstance(details, Mapping):  # pragma: no cover - constructed above
            raise ApprovalError("invalid_state", "host-evidence audit details are malformed")
        return {
            "schema_version": "1",
            "audit_id": event.get("audit_id"),
            "recorded_at": event.get("at"),
            "project_id": event.get("project_id"),
            "human_principal_id": event.get("human_principal_id"),
            "agent_principal_id": event.get("agent_principal_id"),
            "session_id": event.get("session_id"),
            **copy.deepcopy(dict(details)),
        }

    def stop_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.stop_session(request)

    def claim(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.claim(request)

    def authorize_write(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        with self._lock:
            try:
                self._trusted_actor(request)
                self._require_actor_role(self._actor_claims(request), {"proposer"})
                binding_id = _required_string(request, "active_binding_id")
                binding_sha256 = _required_string(request, "active_binding_sha256")
                signature_algorithm = _required_string(
                    request, "active_binding_signature_algorithm"
                )
                signing_key_id = _required_string(request, "active_binding_signing_key_id")
                binding_signature = _required_string(request, "active_binding_signature")
                if not _HASH_RE.fullmatch(binding_sha256):
                    raise ApprovalError(
                        "active_binding_mismatch", "active binding digest is malformed"
                    )
                record = self._active_bindings.get(binding_id)
                if not isinstance(record, Mapping):
                    raise ApprovalError(
                        "active_binding_required",
                        "write authorization requires a registered active binding",
                    )
                if record.get("binding_sha256") != binding_sha256:
                    raise ApprovalError(
                        "active_binding_mismatch",
                        "active binding digest differs from the registered record",
                    )
                if (
                    record.get("signature_algorithm") != signature_algorithm
                    or record.get("signing_key_id") != signing_key_id
                    or record.get("signature") != binding_signature
                    or not self._active_binding_signature_is_valid(record)
                ):
                    raise ApprovalError(
                        "active_binding_mismatch",
                        "active binding signature differs from the registered record",
                    )
                if record.get("status") != "active" or self._now() >= _parse_timestamp(
                    str(record.get("expires_at", ""))
                ):
                    raise ApprovalError(
                        "active_binding_expired",
                        "registered active binding is revoked or expired",
                    )
                binding = record.get("binding")
                if not isinstance(binding, Mapping):
                    raise ApprovalError("invalid_state", "registered active binding is malformed")
                claims = self._actor_claims(request)
                actor_binding = {
                    "agent_principal_id": claims.get("agent_principal_id"),
                    "human_principal_id": claims.get("human_principal_id"),
                    "delegation_root_id": claims.get("delegation_root_id"),
                    "session_id": claims.get("session_id"),
                    "credential_id": claims.get("credential_id"),
                }
                if any(
                    record.get(f"bound_{field}") != value for field, value in actor_binding.items()
                ):
                    raise ApprovalError(
                        "active_binding_principal_mismatch",
                        "registered active binding belongs to another authenticated principal",
                    )
                evidence = self._validate_policy_evidence(
                    request,
                    project_id=str(binding["project_id"]),
                    target_branch=str(binding["target_branch"]),
                    policy_version=str(binding["policy_version"]),
                )
                exact_policy = {
                    "organization_id": str(binding["organization_id"]),
                    "project_id": str(binding["project_id"]),
                    "canonical_remote": str(binding["canonical_remote"]),
                    "git_host_repository_id": str(binding["git_host_repository_id"]),
                    "service_identity": str(binding["service_identity"]),
                    "target_branch": str(binding["target_branch"]),
                    "policy_version": str(binding["policy_version"]),
                    "policy_commit": str(binding["policy_commit"]),
                    "policy_hash": str(binding["policy_hash"]),
                }
                if any(evidence.get(field) != value for field, value in exact_policy.items()):
                    raise ApprovalError(
                        "active_binding_policy_moved",
                        "registered active binding differs from current service policy authority",
                    )
            except ApprovalError as exc:
                return self._response(_error(exc.code, str(exc)))
            delegated = dict(request)
            delegated.pop("active_binding_id", None)
            delegated.pop("active_binding_sha256", None)
            delegated.pop("active_binding_signature_algorithm", None)
            delegated.pop("active_binding_signing_key_id", None)
            delegated.pop("active_binding_signature", None)
            return self._coordination.authorize_write(delegated)

    def register_active_binding(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("register_active_binding", request, self._register_active_binding)

    def _register_active_binding(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        self._require_actor_role(self._actor_claims(request), {"proposer"})
        raw_binding = request.get("binding")
        if not isinstance(raw_binding, Mapping) or set(raw_binding) != ACTIVE_BINDING_BASE_FIELDS:
            raise ApprovalError("invalid_active_binding", "active binding has an unexpected schema")
        binding = dict(raw_binding)
        if binding.get("schema_version") != ACTIVE_BINDING_SCHEMA_VERSION:
            raise ApprovalError(
                "invalid_active_binding", "active binding schema version is unsupported"
            )
        project_id = _required_string(request, "project_id")
        for field in (
            "repository_root",
            "organization_id",
            "project_id",
            "canonical_remote",
            "git_host_repository_id",
            "service_identity",
            "target_branch",
            "policy_version",
            "policy_commit",
            "policy_hash",
            "adapter_sha256",
            "git_executable",
            "git_sha256",
        ):
            value = binding.get(field)
            if not isinstance(value, str) or not value or value != value.strip():
                raise ApprovalError("invalid_active_binding", f"active binding {field} is invalid")
        if not str(binding["repository_root"]).startswith("/") or not str(
            binding["git_executable"]
        ).startswith("/"):
            raise ApprovalError(
                "invalid_active_binding", "active binding host paths must be absolute"
            )
        for field in ("policy_hash", "adapter_sha256", "git_sha256"):
            if not _HASH_RE.fullmatch(str(binding[field])):
                raise ApprovalError(
                    "invalid_active_binding", f"active binding {field} is malformed"
                )
        if not re.fullmatch(r"[0-9a-f]{40}", str(binding["policy_commit"])):
            raise ApprovalError(
                "invalid_active_binding", "active binding policy_commit is malformed"
            )
        tools = binding.get("allowed_read_tools")
        if (
            not isinstance(tools, list)
            or len(tools) != len(set(tools))
            or any(tool not in _ACTIVE_BINDING_READ_TOOLS for tool in tools)
        ):
            raise ApprovalError("invalid_active_binding", "active binding read-tool set is invalid")
        evidence = self._validate_policy_evidence(
            request,
            project_id=project_id,
            target_branch=str(binding["target_branch"]),
            policy_version=str(binding["policy_version"]),
        )
        expected = {
            "organization_id": str(evidence["organization_id"]),
            "project_id": project_id,
            "canonical_remote": str(evidence["canonical_remote"]),
            "git_host_repository_id": str(evidence["git_host_repository_id"]),
            "service_identity": str(evidence["service_identity"]),
            "target_branch": str(evidence["target_branch"]),
            "policy_version": str(evidence["policy_version"]),
            "policy_commit": str(evidence["policy_commit"]),
            "policy_hash": str(evidence["policy_hash"]),
        }
        if any(binding.get(field) != value for field, value in expected.items()):
            raise ApprovalError(
                "active_binding_mismatch",
                "active binding differs from current service policy authority",
            )
        canonical = json.dumps(
            binding,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        if len(canonical) > 65_536:
            raise ApprovalError(
                "invalid_active_binding", "active binding exceeds the service size limit"
            )
        binding_sha256 = active_binding_sha256(binding)
        if self._active_binding_signing_key is None or self._active_binding_signing_key_id is None:
            raise ApprovalError(
                "active_binding_unavailable",
                "service active-binding signing authority is unavailable",
            )
        binding_id = f"active-binding-{binding_sha256[:16]}-{len(self._active_bindings) + 1:08d}"
        claims = self._actor_claims(request)
        registered_at = _timestamp(now)
        expires_at = _timestamp(now + timedelta(seconds=self._active_binding_ttl_seconds))
        signed_envelope = {
            "active_binding_id": binding_id,
            "active_binding_sha256": binding_sha256,
            "active_binding_signature_algorithm": ACTIVE_BINDING_SIGNATURE_ALGORITHM,
            "active_binding_signing_key_id": self._active_binding_signing_key_id,
            "active_binding_registered_at": registered_at,
            "active_binding_expires_at": expires_at,
            "active_binding_status": "active",
            "bound_agent_principal_id": actor.principal_id,
            "bound_human_principal_id": str(claims["human_principal_id"]),
            "bound_delegation_root_id": actor.delegation_root_id,
            "bound_session_id": actor.session_id,
            "bound_credential_id": actor.credential_id,
        }
        signature = (
            "hmac-sha256:"
            + hmac.new(
                self._active_binding_signing_key,
                active_binding_signed_payload(signed_envelope),
                hashlib.sha256,
            ).hexdigest()
        )
        record = {
            "binding_id": binding_id,
            "binding_sha256": binding_sha256,
            "binding": binding,
            "registered_at": registered_at,
            "expires_at": expires_at,
            "status": "active",
            "signature_algorithm": ACTIVE_BINDING_SIGNATURE_ALGORITHM,
            "signing_key_id": self._active_binding_signing_key_id,
            "signature": signature,
            "bound_agent_principal_id": actor.principal_id,
            "bound_human_principal_id": str(claims["human_principal_id"]),
            "bound_delegation_root_id": actor.delegation_root_id,
            "bound_session_id": actor.session_id,
            "bound_credential_id": actor.credential_id,
            "revoked_at": None,
            "revocation_reason": None,
        }
        for prior in self._active_bindings.values():
            prior_binding = prior.get("binding")
            if (
                prior.get("status") == "active"
                and isinstance(prior_binding, Mapping)
                and prior_binding.get("project_id") == project_id
                and prior_binding.get("repository_root") == binding["repository_root"]
            ):
                prior["status"] = "revoked"
                prior["revoked_at"] = registered_at
                prior["revocation_reason"] = "superseded"
        self._active_bindings[binding_id] = record
        self._audit(
            "active_binding.registered",
            now,
            project_id,
            claims,
            {"binding_id": binding_id, "binding_sha256": binding_sha256},
        )
        return {
            **signed_envelope,
            "active_binding_signature": signature,
        }

    def revoke_active_binding(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("revoke_active_binding", request, self._revoke_active_binding)

    def _revoke_active_binding(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        self._require_actor_role(self._actor_claims(request), {"proposer"})
        binding_id = _required_string(request, "active_binding_id")
        binding_sha256 = _required_string(request, "active_binding_sha256")
        record = self._active_bindings.get(binding_id)
        if not isinstance(record, dict) or record.get("binding_sha256") != binding_sha256:
            raise ApprovalError("unknown_active_binding", "active binding does not exist")
        claims = self._actor_claims(request)
        if (
            record.get("bound_agent_principal_id") != actor.principal_id
            or record.get("bound_human_principal_id") != claims.get("human_principal_id")
            or record.get("bound_delegation_root_id") != actor.delegation_root_id
        ):
            raise ApprovalError(
                "active_binding_principal_mismatch",
                "active binding belongs to another authenticated principal",
            )
        if record.get("status") == "active":
            record["status"] = "revoked"
            record["revoked_at"] = _timestamp(now)
            record["revocation_reason"] = "principal_requested"
            binding = record.get("binding")
            self._audit(
                "active_binding.revoked",
                now,
                str(binding.get("project_id")) if isinstance(binding, Mapping) else "unknown",
                claims,
                {
                    "binding_id": binding_id,
                    "binding_sha256": binding_sha256,
                },
            )
        return {
            "active_binding_id": binding_id,
            "active_binding_sha256": binding_sha256,
            "status": "revoked",
            "revoked_at": record.get("revoked_at"),
        }

    def _active_binding_signature_is_valid(self, record: Mapping[str, Any]) -> bool:
        if (
            self._active_binding_signing_key is None
            or self._active_binding_signing_key_id is None
            or record.get("signature_algorithm") != ACTIVE_BINDING_SIGNATURE_ALGORITHM
            or record.get("signing_key_id") != self._active_binding_signing_key_id
        ):
            return False
        signed_envelope = {
            "active_binding_id": record.get("binding_id"),
            "active_binding_sha256": record.get("binding_sha256"),
            "active_binding_signature_algorithm": record.get("signature_algorithm"),
            "active_binding_signing_key_id": record.get("signing_key_id"),
            "active_binding_registered_at": record.get("registered_at"),
            "active_binding_expires_at": record.get("expires_at"),
            "active_binding_status": "active",
            "bound_agent_principal_id": record.get("bound_agent_principal_id"),
            "bound_human_principal_id": record.get("bound_human_principal_id"),
            "bound_delegation_root_id": record.get("bound_delegation_root_id"),
            "bound_session_id": record.get("bound_session_id"),
            "bound_credential_id": record.get("bound_credential_id"),
        }
        try:
            expected = (
                "hmac-sha256:"
                + hmac.new(
                    self._active_binding_signing_key,
                    active_binding_signed_payload(signed_envelope),
                    hashlib.sha256,
                ).hexdigest()
            )
        except (TypeError, ValueError):
            return False
        supplied = record.get("signature")
        return isinstance(supplied, str) and hmac.compare_digest(expected, supplied)

    def renew(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.renew(request)

    def release(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.release(request)

    def takeover(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.takeover(request)

    def send_message(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.send_message(request)

    def read_messages(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.read_messages(request)

    def create_handoff(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.create_handoff(request)

    @staticmethod
    def _delivery_sender(request: Mapping[str, Any], actor: AgentIdentity) -> Mapping[str, str]:
        claims = request.get("_authenticated_actor")
        if not isinstance(claims, Mapping):
            raise ApprovalError(
                "trusted_actor_required", "service-injected authenticated actor is required"
            )
        return {
            "runtime": actor.runtime,
            "agent_principal_id": actor.principal_id,
            "human_principal_id": str(claims.get("human_principal_id", "")),
            "delegation_root_id": actor.delegation_root_id,
            "session_id": actor.session_id,
            "credential_id": actor.credential_id,
        }

    @staticmethod
    def _delivery_error(exc: DeliveryError) -> ApprovalError:
        return ApprovalError(exc.code, str(exc))

    def request_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("request_delivery", request, self._request_delivery)

    def _request_delivery(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        try:
            kind, receiver, payload = validate_delivery_request({
                "delivery_kind": request.get("delivery_kind"),
                "receiver": request.get("receiver"), "payload": request.get("payload"),
            })
            if (payload["artifact_id"].startswith("assignment-obligation-")
                    or payload["pointer"].startswith("agentic-artifact://assignment-obligations/")):
                raise DeliveryError("reserved_delivery_namespace", "assignment delivery is service-owned")
            if kind == "runtime_wakeup":
                state = self._coordination.export_state()
                principal_id = receiver["runtime_principal"]
                principal = self._principal_catalog.get(principal_id)
                registered = state["identities"].get(principal_id, {})
                session = state["sessions"].get(receiver["runtime_session"], {})
                if (
                    principal is None or principal.runtime != receiver["runtime"]
                    or request.get("project_id") not in registered.get("project_ids", ())
                    or any(session.get(field) != value for field, value in {
                        "agent_principal_id": principal_id,
                        "runtime": receiver["runtime"], "project_id": request.get("project_id"),
                        "human_principal_id": registered.get("human_principal_id"),
                        "delegation_root_id": principal.delegation_root_id,
                        "device_id": principal.device_id, "model": principal.model,
                    }.items())
                ):
                    raise DeliveryError(
                        "delivery_receiver_binding_mismatch",
                        "runtime receiver does not match its registered principal and session",
                    )
            result = self._delivery_outbox.request(
                project_id=_required_string(request, "project_id"),
                delivery_kind=kind,
                receiver=receiver,
                payload=payload,
                sender=self._delivery_sender(request, actor),
                now=now,
            )
        except DeliveryError as exc:
            raise self._delivery_error(exc) from exc
        self._audit(
            "delivery.requested",
            now,
            str(result["project_id"]),
            self._actor_claims(request),
            {
                "delivery_id": result["delivery_id"],
                "delivery_kind": result["delivery_kind"],
                "payload_sha256": result["payload_sha256"],
                "goal_digest": result["payload"]["goal_digest"],
            },
        )
        return result

    def _advance_delivery(
        self,
        operation: str,
        request: Mapping[str, Any],
        actor: AgentIdentity,
        now: datetime,
    ) -> JsonObject:
        try:
            if operation == "acknowledge":
                try:
                    obligation = self._assignment_obligations.for_delivery(request.get("delivery_id"))
                except AssignmentDeliveryError:
                    obligation = None
                if obligation is None:
                    raw = self._delivery_outbox.inspect(request.get("delivery_id"))
                    if raw is not None and self._reserved_assignment_reference(raw):
                        raise ApprovalError("assignment_delivery_unknown", "service reference has no obligation binding")
                if obligation is not None:
                    resolution = self._resolve_assignment_delivery(request, actor, now)
                    if resolution["status"] != "resolved":
                        raise ApprovalError(
                            "assignment_work_pending", "acceptance alone cannot acknowledge assignment work"
                        )
            function = getattr(self._delivery_outbox, operation)
            result = function(
                delivery_id=request.get("delivery_id"),
                signature=request.get("delivery_signature"),
                actor=self._delivery_sender(request, actor),
                now=now,
            )
        except DeliveryError as exc:
            raise self._delivery_error(exc) from exc
        self._audit(
            f"delivery.{operation}",
            now,
            str(result["project_id"]),
            self._actor_claims(request),
            {
                "delivery_id": result["delivery_id"],
                "state": result["state"],
                "external_artifact_id": result.get("external_artifact_id"),
                "external_artifact_sha": result.get("external_artifact_sha"),
                "failure_count": result["failure_count"],
                "last_error": result.get("last_error"),
            },
        )
        return result

    def submit_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate(
            "submit_delivery",
            request,
            lambda req, actor, now: self._advance_delivery("submit", req, actor, now),
        )

    def observe_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate(
            "observe_delivery",
            request,
            lambda req, actor, now: self._advance_delivery("observe", req, actor, now),
        )

    def acknowledge_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate(
            "acknowledge_delivery",
            request,
            lambda req, actor, now: self._advance_delivery("acknowledge", req, actor, now),
        )

    def retry_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate(
            "retry_delivery",
            request,
            lambda req, actor, now: self._advance_delivery("retry", req, actor, now),
        )

    def _delivery_recovery_sources(self, actor: AgentIdentity, now: datetime) -> frozenset[str]:
        """Select ended predecessors using trusted session records, not client IDs."""
        state = self._coordination.export_state()
        sessions = state["sessions"]
        current = sessions[actor.session_id]
        if actor.credential_id != current["credential_id"]:
            raise ApprovalError(
                "delivery_polling_credential_required",
                "session recovery requires the principal's polling credential",
            )
        fields = (
            "project_id", "agent_principal_id", "human_principal_id", "delegation_root_id",
            "device_id", "clone_id", "worktree_id", "runtime", "model", "roles",
        )
        if any(current.get(field) is None for field in fields):
            raise ApprovalError("invalid_state", "receiver session binding is incomplete")
        sources = set()
        for session_id, prior in sessions.items():
            if session_id == actor.session_id or any(
                prior.get(field) != current[field] for field in fields
            ):
                continue
            try:
                prior_expiry = _parse_timestamp(str(prior["expires_at"]))
                prior_started = _parse_timestamp(str(prior["started_at"]))
                current_started = _parse_timestamp(str(current["started_at"]))
            except (KeyError, TypeError, ValueError) as exc:
                raise ApprovalError("invalid_state", "receiver session times are malformed") from exc
            # Even a revoked bearer does not prove its process stopped. As in
            # provisioning, wait for a stopped session or heartbeat expiry.
            if prior.get("status") == "active" and now < prior_expiry:
                raise ApprovalError(
                    "delivery_session_ambiguous",
                    "another live session has the same receiver binding",
                )
            if prior.get("status") not in {"active", "stopped"}:
                raise ApprovalError("invalid_state", "receiver session status is malformed")
            if prior_started <= current_started:
                sources.add(session_id)
        return frozenset(sources)

    def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        with self._lock:
            now = self._now()
            if not self._coordination.capabilities().get("available"):
                return self._response(
                    _error(
                        "service_unavailable",
                        "coordination authority is unavailable; delivery is denied",
                    ),
                    now,
                )
            try:
                self._validate_request_fields("read_deliveries", request)
                actor = self._trusted_actor(request)
                limit = request.get("limit", 100)
                if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
                    raise DeliveryError("invalid_delivery_limit", "delivery limit must be 1 through 100")
                recover = request.get("recover_previous_sessions", False)
                if not isinstance(recover, bool):
                    raise ApprovalError("invalid_request", "recover_previous_sessions must be boolean")
                assignment_delivery = request.get("assignment_delivery", False)
                if not isinstance(assignment_delivery, bool):
                    raise ApprovalError("invalid_request", "assignment_delivery must be boolean")
                # Validate the event cursor before changing receipt bindings.
                events = self._delivery_outbox.tail_events(
                    project_id=_required_string(request, "project_id"),
                    after_event_id=(
                        str(request["after_event_id"])
                        if request.get("after_event_id") is not None
                        else None
                    ),
                    limit=limit,
                )
                recovered = self._delivery_outbox.recover_for_receiver(
                    project_id=_required_string(request, "project_id"),
                    actor=self._delivery_sender(request, actor),
                    previous_session_ids=self._delivery_recovery_sources(actor, now),
                    now=now,
                    limit=limit,
                ) if recover else []
                if assignment_delivery:
                    self._materialize_assignment_deliveries(request, actor, now, limit=limit)
                eligible_ids = frozenset(
                    delivery_id
                    for record in self._assignment_obligations.records(
                        project_id=request["project_id"], principal_id=actor.principal_id)
                    if record["intent"]["runtime"] == actor.runtime
                    and record["intent"]["role"] in self._actor_claims(request).get("roles", ())
                    and (record["status"] == "resolved" or record["blocked_reason"] is None)
                    for delivery_id in record["delivery_ids"]
                ) if assignment_delivery else frozenset(
                    delivery_id for delivery_id, record in self._delivery_outbox.export_state()["records"].items()
                    if not self._reserved_assignment_reference(record)
                )
                deliveries, newly_observed = self._delivery_outbox.read_for_receiver(
                    project_id=_required_string(request, "project_id"),
                    actor=self._delivery_sender(request, actor),
                    now=now,
                    limit=limit,
                    eligible_ids=eligible_ids,
                )
                # Only a fully validated poll establishes a proof. The snapshot
                # adapter commits it atomically with this operation's effects.
                proof_request = {
                    "project_id": _required_string(request, "project_id"),
                    "_authenticated_actor": copy.deepcopy(dict(self._actor_claims(request))),
                    **{
                        key: request[key]
                        for key in ("credential_submission_id", "credential_assignment_id")
                        if key in request
                    },
                }
                self._watcher_polls[actor.session_id] = {
                    "seen_at": _timestamp(now), "request": proof_request,
                }
            except (ApprovalError, DeliveryError) as exc:
                return self._response(_error(exc.code, str(exc)), now)
            for recovery in recovered:
                self._audit(
                    "delivery.receiver_rebound", now,
                    _required_string(request, "project_id"), self._actor_claims(request), recovery,
                )
            for delivery_id in newly_observed:
                self._audit(
                    "delivery.receiver_observed",
                    now,
                    _required_string(request, "project_id"),
                    self._actor_claims(request),
                    {"delivery_id": delivery_id},
                )
            return self._response(
                {
                    "ok": True,
                    "deliveries": deliveries,
                    "recovered_deliveries": recovered,
                    "events": events,
                    "next_event_id": events[-1]["event_id"] if events else None,
                    "delivery_semantics": "at_least_once_until_durable_handled_receipt",
                },
                now,
            )

    def _sync_assignment_obligations(self, now: datetime) -> None:
        """Persist stage responsibility in the same transaction as approval state."""

        intents = []
        for submission_id in self._submission_ids:
            submission = self._approval.submission(submission_id)
            goal = dict(submission.trusted_context).get("goal_contract_sha256")
            if not isinstance(goal, str):
                continue
            for assignment in self._approval.assignments(submission_id, current_only=True):
                work = self._assignment_work(assignment, resume_merge=True)
                if work is None or assignment.identity.runtime not in {"claude", "codex"}:
                    continue
                authorization = work.get("authorization", {})
                expires = assignment.expires_at
                if authorization:
                    expires = min(expires, _parse_timestamp(authorization["expires_at"]))
                intents.append({
                    "schema_version": "1", "producer": "governance-assignment-stage",
                    "project_id": submission.repository_id, "submission_id": submission_id,
                    "assignment_id": assignment.assignment_id,
                    "agent_principal_id": assignment.identity.principal_id,
                    "runtime": assignment.identity.runtime, "role": assignment.role.value,
                    "purpose": assignment.purpose.value,
                    "input_bundle_sha256": assignment.input_bundle_hash,
                    "goal_digest": goal.removeprefix("sha256:"),
                    "operation": work["operation"],
                    "authorization_id": authorization.get("authorization_id"),
                    "expires_at": _timestamp(expires),
                })
        resolutions = {}
        for identifier, record in self._assignment_obligations.export_state()["records"].items():
            intent = record["intent"]
            if record["status"] != "pending":
                continue
            if record["blocked_reason"] is not None:
                resolutions[identifier] = record["blocked_reason"]
            elif now >= _parse_timestamp(intent["expires_at"]):
                resolutions[identifier] = "blocked_assignment_expired"
            elif (intent["purpose"] == "integration"
                  and self._approval.state(intent["submission_id"]) is SubmissionState.INTEGRATING):
                resolutions[identifier] = "blocked_authorization_unavailable"
        try:
            self._assignment_obligations.synchronize(intents, _timestamp(now), resolutions)
        except AssignmentDeliveryError as exc:
            raise ApprovalError("invalid_state", str(exc)) from exc

    @staticmethod
    def _reserved_assignment_reference(delivery: Mapping[str, Any]) -> bool:
        payload = delivery["payload"]
        return (payload["artifact_id"].startswith("assignment-obligation-")
                or payload["pointer"].startswith("agentic-artifact://assignment-obligations/"))

    def _current_delivery_policy(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        evidence = request.get("_service_policy_evidence", {})
        if not isinstance(evidence, Mapping):
            raise ApprovalError("invalid_policy_evidence", "current service policy is missing")
        return self._validate_policy_evidence(
            request, project_id=request["project_id"],
            target_branch=evidence.get("target_branch"), policy_version=evidence.get("policy_version"),
        )

    def _block_submission_deliveries(self, submission_id: str) -> None:
        self._sync_assignment_obligations(self._now())
        self._assignment_obligations.block_submission(submission_id)
        submission = self._approval.submission(submission_id)
        for record in self._assignment_obligations.records(project_id=submission.repository_id):
            if record["intent"]["submission_id"] == submission_id:
                self._assignment_obligations.mark_blocked(record["obligation_id"], "policy_moved")
        self._revoke_submission_assignment_credentials(submission_id, self._now(), reason="policy_moved")

    def _submission_delivery_blocked(self, submission_id: str) -> bool:
        return self._assignment_obligations.submission_blocked(submission_id)

    def _materialize_assignment_deliveries(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime, *, limit: int,
    ) -> None:
        # Only this validated receiver can request transport materialization.
        # The immutable intent identifies the service as the work producer.
        project = _required_string(request, "project_id")
        self._delivery_recovery_sources(actor, now)
        self._current_delivery_policy(request)
        self._sync_assignment_obligations(now)
        claims = self._actor_claims(request)
        eligible = set()
        for submission_id in self._submission_ids:
            submission = self._approval.submission(submission_id)
            if submission.repository_id != project:
                continue
            if not any(
                item.identity.principal_id == actor.principal_id
                and item.identity.runtime == actor.runtime and item.role.value in claims.get("roles", ())
                for item in self._approval.assignments(submission_id, current_only=True)
            ):
                continue
            try:
                self._validate_policy_for_submission(request, submission)
            except ApprovalError as exc:
                # An unrelated or stale policy never grants delivery authority.
                # A current eligible submission may still be processed.
                if exc.code != "policy_binding_mismatch":
                    raise
                self._block_submission_deliveries(submission_id)
                continue
            eligible.add(submission_id)
            self._reconcile_expired_assignments(
                submission_id, submission, actor_claims=self._actor_claims(request), now=now,
            )
        self._sync_assignment_obligations(now)
        sender = self._delivery_sender(request, actor)
        created = 0
        for obligation in self._assignment_obligations.records(
            project_id=project, principal_id=actor.principal_id,
        ):
            if obligation["status"] != "pending" or obligation["blocked_reason"] is not None:
                continue
            intent = obligation["intent"]
            if (intent["submission_id"] not in eligible or intent["role"] not in claims.get("roles", ())
                    or intent["runtime"] != actor.runtime):
                continue
            # Recovery must preserve an existing live envelope, even across a
            # session change. A new transport TTL never extends the work TTL.
            existing = [self._delivery_outbox.inspect(did) for did in obligation["delivery_ids"]]
            if any(record is not None and record["state"] not in {"dead_letter", "acknowledged"}
                   and now < _parse_timestamp(record["expires_at"]) for record in existing):
                continue
            if created >= limit:
                break
            delivery = self._delivery_outbox.request(
                project_id=project, delivery_kind="runtime_wakeup",
                receiver={"type": "runtime", "runtime": actor.runtime,
                          "runtime_principal": actor.principal_id, "runtime_session": actor.session_id},
                payload=assignment_delivery_payload(intent), sender=sender, now=now, fresh_record=True,
            )
            self._assignment_obligations.attach(obligation["obligation_id"], delivery["delivery_id"])
            self._delivery_outbox.submit(
                delivery_id=delivery["delivery_id"], signature=delivery["signature"], actor=sender, now=now,
            )
            created += 1

    def _resolve_assignment_delivery(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime,
    ) -> JsonObject:
        try:
            delivery = self._delivery_outbox.resolve_for_receiver(
                delivery_id=request.get("delivery_id"), signature=request.get("delivery_signature"),
                actor=self._delivery_sender(request, actor), now=now,
            )
            obligation = self._assignment_obligations.for_delivery(delivery["delivery_id"])
            intent = obligation["intent"]
            if (
                delivery["project_id"] != request.get("project_id")
                or delivery["payload"] != assignment_delivery_payload(intent)
                or intent["project_id"] != request.get("project_id")
                or intent["agent_principal_id"] != actor.principal_id
                or intent["runtime"] != actor.runtime
            ):
                raise ApprovalError("assignment_delivery_mismatch", "reference differs from service obligation")
            self._require_actor_role(self._actor_claims(request), {intent["role"]})
            submission = self._approval.submission(intent["submission_id"])
            self._current_delivery_policy(request)
            # A historical receipt grants no work authority. A policy movement
            # permanently blocks old obligations until a new submission exists.
            try:
                self._validate_policy_for_submission(request, submission)
            except ApprovalError as exc:
                if exc.code != "policy_binding_mismatch":
                    raise
                self._block_submission_deliveries(intent["submission_id"])
            else:
                self._reconcile_expired_assignments(
                    intent["submission_id"], submission, actor_claims=self._actor_claims(request), now=now,
                )
            self._sync_assignment_obligations(now)
            obligation = self._assignment_obligations.for_delivery(delivery["delivery_id"])
            return {**obligation, "delivery_id": delivery["delivery_id"]}
        except (AssignmentDeliveryError, DeliveryError) as exc:
            raise ApprovalError(getattr(exc, "code", "assignment_delivery_unknown"), str(exc)) from exc

    def set_available(self, available: bool) -> None:
        self._coordination.set_available(available)

    # -- Phase 3/4 canonical operations ---------------------------------

    def submit_change(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("submit_change", request, self._submit_change)

    def _submit_change(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        untrusted_gate_fields = {
            "evidence",
            "policy_evidence",
            "claim_valid",
            "handoff_valid",
            "identity_valid",
            "policy_active",
            "fencing_token_valid",
            "protected_branch_checks_passed",
        }
        supplied_gate = next((field for field in untrusted_gate_fields if field in request), None)
        if supplied_gate is not None:
            raise ApprovalError(
                "untrusted_evidence_field",
                f"{supplied_gate} is service-owned and cannot be supplied directly",
            )
        actor_claims = self._actor_claims(request)
        project_id = _required_string(request, "project_id")
        organization_id = _required_string(request, "organization_id")
        task_id = _required_string(request, "task_id")
        submission_kind = request.get("submission_kind", "implementation")
        if submission_kind not in {"implementation", "task_proposal"}:
            raise ApprovalError(
                "invalid_submission_kind",
                "submission_kind must be implementation or task_proposal",
            )
        head_sha = _full_sha(request, "head_sha")
        base_sha = _full_sha(request, "base_sha")
        target_sha = _full_sha(request, "target_sha")
        target_branch = _required_string(request, "target_branch")
        policy_version = _required_string(request, "policy_version")
        policy = self._validate_policy_evidence(
            request,
            project_id=project_id,
            target_branch=target_branch,
            policy_version=policy_version,
        )
        handoff_paths, handoff, claim = self._validate_handoff(
            request,
            actor,
            project_id=project_id,
            task_id=task_id,
            head_sha=head_sha,
        )
        verified = self._verify_submission(
            request,
            organization_id=organization_id,
            project_id=project_id,
            task_id=task_id,
            target_branch=target_branch,
            head_sha=head_sha,
            base_sha=base_sha,
            target_sha=target_sha,
            policy_version=policy_version,
            policy=policy,
            handoff_paths=handoff_paths,
            claim_authority=self._service_claim_authority(
                project_id=project_id,
                task_id=task_id,
                actor=actor,
                claim=claim,
                handoff=handoff,
            ),
            submission_kind=submission_kind,
        )
        action = request.get("action", "submit")
        if action not in {"prepare", "submit"}:
            raise ApprovalError("invalid_request", "submission action must be prepare or submit")
        escalation_key = f"{project_id}\0{task_id}"
        existing_escalation = self._terminal_goal_escalations.get(escalation_key)
        if existing_escalation is not None:
            return {
                "state": SubmissionState.HUMAN_ESCALATION_REQUIRED.value,
                "escalation": copy.deepcopy(existing_escalation),
                "assignments": [],
            }
        existing_submission = self._approval.submission_for_task(
            organization_id, project_id, task_id
        )
        if existing_submission is not None and (
            self._approval.state(existing_submission.submission_id)
            is SubmissionState.HUMAN_ESCALATION_REQUIRED
            or self._approval.human_escalation_reasons(existing_submission.submission_id)
        ):
            return {
                "state": SubmissionState.HUMAN_ESCALATION_REQUIRED.value,
                "submission_id": existing_submission.submission_id,
                "escalation_reasons": list(
                    self._approval.human_escalation_reasons(existing_submission.submission_id)
                ),
                "assignments": [],
            }
        effective_escalation_reasons = set(verified.escalation_reasons)
        if verified.goal_contract is not None:
            expected_coordination_path = f".agents/tasks/{task_id}.json"
            coordination_paths = tuple(verified.coordination_metadata_paths)
            coordination_metadata_is_exact = coordination_paths in (
                (),
                (expected_coordination_path,),
            ) and all(path in verified.changed_paths for path in coordination_paths)
            excluded = set(coordination_paths) if coordination_metadata_is_exact else set()
            autonomous_paths = tuple(
                path for path in verified.changed_paths if path not in excluded
            )
            risk_paths = (
                tuple(
                    path
                    for path in verified.goal_contract["scope"]
                    if path != expected_coordination_path
                )
                if verified.submission_kind == "task_proposal"
                else autonomous_paths
            )
            if classify_risk(risk_paths)[0] is RiskTier.SECURITY_GOVERNANCE:
                effective_escalation_reasons.add("security_or_legal")
        if effective_escalation_reasons:
            goal = (
                canonical_goal(verified.goal_contract)
                if verified.goal_contract is not None
                else None
            )
            required_json = canonical_json(
                sorted([list(item) for item in verified.required_checks])
            )
            escalation: JsonObject = {
                "escalation_id": f"goal-escalation-{secrets.token_hex(16)}",
                "state": SubmissionState.HUMAN_ESCALATION_REQUIRED.value,
                "organization_id": organization_id,
                "project_id": project_id,
                "task_id": task_id,
                "head_sha": head_sha,
                "base_sha": base_sha,
                "target_sha": target_sha,
                "target_branch": target_branch,
                "goal_sha256": goal_digest(goal) if goal is not None else None,
                "policy_version": policy_version,
                "policy_commit": str(policy["policy_commit"]),
                "policy_hash": str(policy["policy_hash"]),
                "required_ci_sha256": hashlib.sha256(required_json.encode("utf-8")).hexdigest(),
                "pull_request_number": verified.pull_request_number,
                "pull_request_node_id": verified.pull_request_node_id,
                "writer_principal_id": actor.principal_id,
                "writer_vendor": actor.vendor,
                "reasons": list(sorted(effective_escalation_reasons)),
                "created_at": _timestamp(now),
                "resolved_at": None,
            }
            self._terminal_goal_escalations[escalation_key] = escalation
            self._audit(
                "submission.human_escalation_required",
                now,
                project_id,
                actor_claims,
                escalation,
            )
            return {
                "state": SubmissionState.HUMAN_ESCALATION_REQUIRED.value,
                "escalation": copy.deepcopy(escalation),
                "assignments": [],
            }
        if action == "prepare":
            if verified.goal_contract is None:
                raise ApprovalError(
                    "goal_contract_required",
                    "only a complete goal contract can issue an autonomous merge challenge",
                )
            return self._issue_submission_challenge(
                request,
                actor,
                now,
                policy=policy,
                handoff=handoff,
                verified=verified,
            )
        challenge = self._consume_submission_challenge(
            request,
            actor,
            now,
            policy=policy,
            handoff=handoff,
            verified=verified,
        )
        writer_goal_acknowledgement = self._writer_goal_acknowledgement(
            actor, verified, policy, challenge
        )
        paths = verified.changed_paths
        verification, verification_hash = self._normalize_verification_evidence(
            verified.verification_evidence,
            source="trusted submission verifier",
        )
        trusted_context = self._trusted_assignment_context(
            policy=policy,
            handoff=handoff,
            verification=verification,
            verification_hash=verification_hash,
            verified=verified,
            writer_goal_acknowledgement=writer_goal_acknowledgement,
        )

        evidence = EvidenceStatus(
            deterministic_checks_passed=verified.deterministic_checks_passed,
            claim_valid=True,
            handoff_valid=True,
            identity_valid=True,
            policy_active=True,
            fencing_token_valid=True,
            protected_branch_checks_passed=bool(policy["protected_branch_verified"]),
        )
        revert_of = request.get("revert_of_submission_id")
        revision_of = request.get("revision_of_submission_id")
        if submission_kind == "task_proposal" and (
            revert_of is not None or revision_of is not None
        ):
            raise ApprovalError(
                "invalid_submission_kind",
                "task proposals establish a new immutable task lineage",
            )
        if revert_of is not None and revision_of is not None:
            raise ApprovalError(
                "invalid_request",
                "a governed revert cannot also revise an ordinary submission lineage",
            )
        if revert_of is not None:
            self._require_actor_role(actor_claims, {"rollback"})
            if not isinstance(revert_of, str) or not revert_of:
                raise ApprovalError("invalid_request", "revert_of_submission_id must be a string")
            assignment_id = _required_string(request, "assignment_id")
            assignment = self._assignment_actor(revert_of, assignment_id, actor)
            self._require_assignment_scope(request, assignment, actor)
            if assignment.purpose is not AssignmentPurpose.ROLLBACK:
                raise ApprovalError("role_separation", "only a rollback assignment may propose")
            original = self._approval.submission(revert_of)
            merge_id = _required_string(request, "merge_id")
            if self._recorded_merges.get(revert_of) != merge_id:
                raise ApprovalError(
                    "merge_binding_mismatch", "revert is not bound to the recorded original merge"
                )
            expected_task = f"revert:{original.task_id}"
            if task_id != expected_task:
                raise ApprovalError(
                    "revert_task_mismatch",
                    f"governed revert task must be {expected_task}",
                )
            if (target_branch, policy_version) != (
                original.target_branch,
                original.policy_version,
            ):
                raise ApprovalError(
                    "policy_binding_mismatch", "revert changed target policy binding"
                )
            submission = self._approval.propose_revert(
                revert_of,
                assignment_id,
                acting=actor,
                head_sha=head_sha,
                base_sha=base_sha,
                target_sha=target_sha,
                paths=paths,
                evidence=evidence,
                reason=_required_string(request, "reason"),
                trusted_context=trusted_context,
            )
            event_type = "revert.submitted"
        else:
            self._require_actor_role(actor_claims, {"proposer"})
            if any(field in request for field in ("assignment_id", "reason", "merge_id")):
                raise ApprovalError(
                    "invalid_request", "rollback-only fields require revert_of_submission_id"
                )
            if revision_of is not None:
                if not isinstance(revision_of, str) or not revision_of:
                    raise ApprovalError(
                        "invalid_request", "revision_of_submission_id must be a string"
                    )
                original = self._approval.submission(revision_of)
                if revision_of != original.lineage_id:
                    raise ApprovalError(
                        "revision_lineage_mismatch",
                        "revision must name the durable root submission lineage",
                    )
                if (
                    original.organization_id,
                    original.repository_id,
                    original.task_id,
                    original.target_branch,
                    original.policy_version,
                ) != (
                    organization_id,
                    project_id,
                    task_id,
                    target_branch,
                    policy_version,
                ):
                    raise ApprovalError(
                        "revision_lineage_mismatch",
                        "revision changed the task, repository, branch, or policy lineage",
                    )
                if "code_actor_principal_ids" in request:
                    supplied_code_actors = {
                        item.principal_id for item in self._code_actors(request, actor)
                    }
                    existing_code_actors = {item.principal_id for item in original.code_actors}
                    if supplied_code_actors != existing_code_actors:
                        raise ApprovalError(
                            "revision_lineage_mismatch",
                            "revision code actors differ from the durable lineage",
                        )
                submission = self._approval.revise(
                    revision_of,
                    acting=actor,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    target_sha=target_sha,
                    paths=paths,
                    evidence=evidence,
                    trusted_context=trusted_context,
                )
                self._revoke_submission_assignment_credentials(revision_of, now)
                event_type = "submission.revised"
            else:
                code_actors = self._code_actors(request, actor)
                submission = self._approval.submit(
                    SubmissionRequest(
                        organization_id=organization_id,
                        repository_id=project_id,
                        task_id=task_id,
                        proposer=actor,
                        head_sha=head_sha,
                        base_sha=base_sha,
                        target_branch=target_branch,
                        target_sha=target_sha,
                        policy_version=policy_version,
                        paths=paths,
                        evidence=evidence,
                        code_actors=code_actors,
                        trusted_context=trusted_context,
                    )
                )
                event_type = "submission.created"
        if submission.submission_id not in self._submission_ids:
            self._submission_ids.append(submission.submission_id)
        submission_evidence = self._verification_evidence.setdefault(submission.submission_id, {})
        round_key = str(submission.review_round)
        if round_key in submission_evidence:
            raise ApprovalError(
                "invalid_state", "verification evidence already exists for this review round"
            )
        submission_evidence[round_key] = {
            "sha256": verification_hash,
            "value": verification,
            "changed_paths": list(paths),
        }
        submission_state = self._approval.state(submission.submission_id)
        escalation_reasons = self._approval.human_escalation_reasons(submission.submission_id)
        if submission_state is SubmissionState.HUMAN_ESCALATION_REQUIRED:
            self._revoke_submission_assignment_credentials(submission.submission_id, now)
            event_type = "submission.human_escalation_required"
        assignments = self._approval.assignments(submission.submission_id, current_only=True)
        audit_payload: JsonObject = {
            "submission_id": submission.submission_id,
            "task_id": submission.task_id,
            "head_sha": submission.head_sha,
            "review_round": submission.review_round,
            "handoff_id": handoff["handoff_id"],
            "policy_commit": policy["policy_commit"],
            "verification_evidence_sha256": verification_hash,
        }
        if escalation_reasons:
            audit_payload["reasons"] = list(escalation_reasons)
        self._audit(
            event_type,
            now,
            project_id,
            actor_claims,
            audit_payload,
        )
        response: JsonObject = {
            "submission": _jsonable(submission),
            "state": submission_state.value,
            "assignments": _jsonable(assignments),
            "verification_evidence_sha256": verification_hash,
        }
        if escalation_reasons:
            response["escalation_reasons"] = list(escalation_reasons)
        return response

    def publication_sources(self, *, accepted_after: datetime | None = None,
                            attestation_id: str | None = None) -> list[JsonObject]:
        """Internal historical projection; never authenticates a worker or posts.

        Persistence calls this inside its transaction. Historical review and
        submission records retain provenance even after the worker exits.
        """
        sources = []
        for submission_id in self._submission_ids:
            for review in self._approval.review_attestations(submission_id, current_only=False):
                if ((accepted_after is not None and review.timestamp < accepted_after)
                        or (attestation_id is not None and review.attestation_id != attestation_id)):
                    continue
                if review.goal_sha256 is None:
                    sources.append({"review": _jsonable(review),
                                    "unsupported_reason": "legacy_review_without_goal"})
                    continue
                events = [event for event in self._governance_audit
                          if event["event_type"] == "review.recorded"
                          and event["details"].get("attestation_id") == review.attestation_id]
                if len(events) != 1:
                    raise RuntimeError("publication_source_audit_missing_or_ambiguous")
                event = events[0]
                assignment_id = event["details"]["assignment_id"]
                bundle = self._approval.assignment_input_bundle(submission_id, assignment_id)
                assignment = next(item for item in self._approval.assignments(submission_id)
                                  if item.assignment_id == assignment_id)
                if (event["agent_principal_id"] != review.reviewer.principal_id
                        or event["session_id"] != review.reviewer.session_id
                        or event["details"]["submission_id"] != submission_id
                        or assignment.identity != review.reviewer
                        or any(bundle["checkout"][key] != getattr(review, key)
                               for key in ("head_sha", "base_sha", "target_sha", "target_branch"))
                        or bundle["goal_contract"]["sha256"] != review.goal_sha256
                        or any(bundle["policy"][key] != getattr(review, "policy_" + key)
                               for key in ("version", "commit", "hash"))):
                    raise RuntimeError("publication_source_assignment_mismatch")
                target = bundle["goal_contract"]["pull_request"]
                sources.append({
                    "review": _jsonable(review),
                    "human_principal_id": event["human_principal_id"],
                    "assignment_id": assignment_id,
                    "input_bundle_sha256": assignment.input_bundle_hash,
                    "review_round": assignment.review_round,
                    "pull_request_number": target["number"],
                    "pull_request_node_id": target["node_id"],
                })
        return sources

    def publication_is_current(self, source: Mapping[str, Any]) -> bool:
        review = source["review"]
        current = self._approval.submission(review["submission_id"])
        return (current.review_round == source["review_round"]
                and current.head_sha == review["head_sha"]
                and current.policy_version == review["policy_version"]
                and dict(current.trusted_context).get("goal_contract_sha256") == review["goal_sha256"]
                and dict(current.trusted_context).get("policy_commit") == review["policy_commit"])

    @staticmethod
    def _merge_effect_source_sha256(source: Mapping[str, Any]) -> str:
        encoded = json.dumps(
            source,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        return hashlib.sha256(encoded.encode()).hexdigest()

    def _capture_merge_effect_source(
        self,
        authorization_id: str,
        assignment: Assignment,
        event: Mapping[str, Any],
    ) -> JsonObject:
        """Seal mutable assignment data at the authorization boundary."""

        metadata = self._merge_authorizations[authorization_id]
        bundle = self._approval.assignment_input_bundle(
            assignment.submission_id, assignment.assignment_id
        )
        task = bundle.get("task", {})
        checkout = bundle.get("checkout", {})
        policy = bundle.get("policy", {})
        pull_request = bundle.get("goal_contract", {}).get("pull_request", {})
        if (
            metadata.get("head_sha") != checkout.get("head_sha")
            or metadata.get("target_sha") != assignment.target_sha
            or metadata.get("assignment_id") != assignment.assignment_id
            or metadata.get("submission_id") != assignment.submission_id
            or metadata.get("target_sha") != checkout.get("target_sha")
            or metadata.get("policy_version") != policy.get("version")
            or metadata.get("policy_commit") != policy.get("commit")
            or metadata.get("policy_hash") != policy.get("hash")
            or str(metadata.get("pull_request_number")) != str(pull_request.get("number"))
            or metadata.get("pull_request_node_id") != pull_request.get("node_id")
            or event.get("project_id") != task.get("repository_id")
            or event.get("agent_principal_id") != assignment.identity.principal_id
            or event.get("session_id") != assignment.identity.session_id
            or event.get("details", {}).get("submission_id") != assignment.submission_id
            or event.get("details", {}).get("assignment_id") != assignment.assignment_id
            or event.get("details", {}).get("head_sha") != metadata.get("head_sha")
            or event.get("details", {}).get("target_sha") != metadata.get("target_sha")
            or event.get("details", {}).get("prospective_merge_sha")
            != metadata.get("prospective_merge_sha")
        ):
            raise RuntimeError("merge_effect_source_binding_mismatch")
        return {
            "schema_version": "1",
            "authorization_id": authorization_id,
            "submission_id": assignment.submission_id,
            "assignment_id": assignment.assignment_id,
            "authorization": {
                field: copy.deepcopy(metadata.get(field))
                for field in _MERGE_EFFECT_AUTHORIZATION_FIELDS
            },
            "submission": {
                "organization_id": task.get("organization_id"),
                "repository_id": task.get("repository_id"),
                "task_id": task.get("task_id"),
                "target_branch": checkout.get("target_branch"),
                "base_sha": checkout.get("base_sha"),
                "head_sha": checkout.get("head_sha"),
                "review_round": bundle.get("assignment", {}).get("review_round"),
                "policy_version": policy.get("version"),
            },
            "integrator": _jsonable(assignment.identity),
            "assignment_input_bundle": bundle,
            "assignment_input_bundle_sha256": assignment.input_bundle_hash,
            "authorized_audit": copy.deepcopy(event),
        }

    def merge_effect_sources(
        self,
        *,
        authorized_after: datetime | None = None,
        authorization_id: str | None = None,
    ) -> list[JsonObject]:
        """Project committed merge subjects; never permission to execute one."""

        sources: list[JsonObject] = []
        for current_id, metadata in self._merge_authorizations.items():
            if authorization_id is not None and current_id != authorization_id:
                continue
            issued_at = _parse_timestamp(str(metadata.get("issued_at", "")))
            if authorized_after is not None and issued_at < authorized_after:
                continue
            source = metadata.get("effect_source")
            source_sha256 = metadata.get("effect_source_sha256")
            if (
                not isinstance(source, Mapping)
                or not isinstance(source_sha256, str)
                or self._merge_effect_source_sha256(source) != source_sha256
                or source.get("authorization_id") != current_id
                or source.get("submission_id") != metadata.get("submission_id")
                or source.get("assignment_id") != metadata.get("assignment_id")
                or source.get("authorization")
                != {
                    field: metadata.get(field)
                    for field in _MERGE_EFFECT_AUTHORIZATION_FIELDS
                }
                or source.get("authorized_audit") not in self._governance_audit
            ):
                raise RuntimeError("merge_effect_source_missing_or_ambiguous")
            sources.append(copy.deepcopy(dict(source)))
        return sources

    def reconcile_observed_merge(
        self,
        source: Mapping[str, Any],
        observation: Any,
        *,
        service_identity: str,
        settled_at: datetime,
    ) -> JsonObject:
        """Internal service settlement of one immutable external outcome."""

        from agentic_task.github_integration import HistoricalMergeObservation

        with self._lock:
            if (
                not isinstance(observation, HistoricalMergeObservation)
                or not isinstance(service_identity, str)
                or not service_identity
                or settled_at.tzinfo is None
                or settled_at.utcoffset() is None
            ):
                raise ApprovalError("invalid_merge_recovery", "merge recovery input is invalid")
            authorization_id = str(source.get("authorization_id", ""))
            committed = self.merge_effect_sources(authorization_id=authorization_id)
            if len(committed) != 1 or committed[0] != source:
                raise ApprovalError(
                    "merge_effect_source_conflict",
                    "saved merge source differs from committed governance history",
                )
            authorization = source["authorization"]
            submission = source["submission"]
            subject = observation.subject
            if (
                source.get("submission_id") != authorization.get("submission_id")
                or source.get("assignment_id") != authorization.get("assignment_id")
                or subject.head_sha != authorization.get("head_sha")
                or subject.target_sha != authorization.get("target_sha")
                or subject.merge_commit_sha != authorization.get("prospective_merge_sha")
                or subject.merge_tree_sha != authorization.get("prospective_tree_sha")
                or subject.pull_request_number != authorization.get("pull_request_number")
                or subject.pull_request_node_id != authorization.get("pull_request_node_id")
                or subject.target_branch != submission.get("target_branch")
            ):
                raise ApprovalError(
                    "merge_effect_subject_conflict",
                    "historical observation differs from its committed merge subject",
                )
            try:
                merge = self._approval.reconcile_observed_merge(
                    str(source["submission_id"]),
                    authorization_id,
                    str(source["assignment_id"]),
                    review_round=int(submission["review_round"]),
                    observed_head_sha=subject.head_sha,
                    observed_target_sha=subject.target_sha,
                    merge_commit_sha=subject.merge_commit_sha,
                    merged_at=_parse_timestamp(observation.merged_at),
                )
            except ApprovalError as exc:
                if exc.code == "historical_merge_conflict":
                    return {
                        "disposition": "historical",
                        "reason": exc.code,
                        "authorization_id": authorization_id,
                        "submission_id": source["submission_id"],
                    }
                raise
            metadata = self._merge_authorizations[authorization_id]
            metadata["used_at"] = observation.merged_at
            self._recorded_merges[str(source["submission_id"])] = merge.merge_id
            self._rebuild_latest_merges()
            settled_at = settled_at.astimezone(timezone.utc)
            self._sync_assignment_obligations(settled_at)
            if not any(
                event["event_type"] == "merge.recovered"
                and event["details"].get("authorization_id") == authorization_id
                for event in self._governance_audit
            ):
                self._audit(
                    "merge.recovered",
                    settled_at,
                    str(submission["repository_id"]),
                    {
                        "human_principal_id": None,
                        "agent_principal_id": service_identity,
                        "session_id": f"merge-recovery:{authorization_id}",
                    },
                    {
                        "submission_id": source["submission_id"],
                        "merge_id": merge.merge_id,
                        "merge_commit_sha": merge.merge_commit_sha,
                        "authorization_id": authorization_id,
                        "merged_at": observation.merged_at,
                        "observed_at": observation.observed_at,
                    },
                )
            return {
                "disposition": "settled",
                "reason": None,
                "authorization_id": authorization_id,
                "submission_id": source["submission_id"],
                "merge_id": merge.merge_id,
                "state": self._approval.state(str(source["submission_id"])).value,
            }

    def record_review(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("record_review", request, self._record_review)

    def _record_review(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        submission_id, assignment, submission = self._governed_assignment(request, actor)
        if assignment.purpose not in {
            AssignmentPurpose.PRIMARY_REVIEW,
            AssignmentPurpose.REPLACEMENT_REVIEW,
        }:
            raise ApprovalError("role_separation", "assignment cannot record a review")
        self._require_actor_role(self._actor_claims(request), {assignment.role.value})
        try:
            escalation_reasons = validate_escalations(
                _string_sequence(request, "escalation_reasons")
            )
        except GoalContractError as exc:
            raise ApprovalError("invalid_escalation_reason", str(exc)) from exc
        if escalation_reasons:
            reasons = self._approval.require_human_escalation(
                submission_id,
                assignment.assignment_id,
                acting=actor,
                reasons=escalation_reasons,
            )
            self._revoke_submission_assignment_credentials(submission_id, now)
            self._audit(
                "review.human_escalation_required",
                now,
                submission.repository_id,
                self._actor_claims(request),
                {
                    "submission_id": submission_id,
                    "assignment_id": assignment.assignment_id,
                    "head_sha": submission.head_sha,
                    "reasons": list(reasons),
                },
            )
            return {
                "state": SubmissionState.HUMAN_ESCALATION_REQUIRED.value,
                "escalation_reasons": list(reasons),
                "assignments": [],
            }
        try:
            verdict = Verdict(_required_string(request, "verdict"))
        except ValueError as exc:
            raise ApprovalError("invalid_request", "verdict must be approve or reject") from exc
        findings_raw = request.get("findings", [])
        if not isinstance(findings_raw, list):
            raise ApprovalError("invalid_request", "findings must be a list")
        findings: list[ReviewFinding] = []
        for item in findings_raw:
            if not isinstance(item, Mapping):
                raise ApprovalError("invalid_request", "each finding must be an object")
            blocking = item.get("blocking", True)
            if not isinstance(blocking, bool):
                raise ApprovalError("invalid_request", "finding blocking must be boolean")
            finding_id = item.get("finding_id")
            summary = item.get("summary")
            if not isinstance(finding_id, str) or not isinstance(summary, str):
                raise ApprovalError("invalid_request", "finding_id and summary must be strings")
            findings.append(ReviewFinding(finding_id, summary, blocking))
        checks = list(_string_sequence(request, "checks"))
        evidence = list(_string_sequence(request, "review_evidence"))
        limitations = tuple(_string_sequence(request, "limitations"))
        goal_context = dict(submission.trusted_context).get("goal_contract_sha256")
        raw_goal_acknowledgement = request.get("goal_acknowledgement")
        goal_acknowledgement: Mapping[str, Any] | None = None
        if goal_context is not None:
            if limitations:
                reasons = self._approval.require_human_escalation(
                    submission_id,
                    assignment.assignment_id,
                    acting=actor,
                    reasons=("ambiguous_goal",),
                )
                self._revoke_submission_assignment_credentials(submission_id, now)
                self._audit(
                    "review.human_escalation_required",
                    now,
                    submission.repository_id,
                    self._actor_claims(request),
                    {
                        "submission_id": submission_id,
                        "assignment_id": assignment.assignment_id,
                        "head_sha": submission.head_sha,
                        "reasons": list(reasons),
                        "limitations": list(limitations),
                    },
                )
                return {
                    "state": SubmissionState.HUMAN_ESCALATION_REQUIRED.value,
                    "escalation_reasons": list(reasons),
                    "assignments": [],
                }
            if not isinstance(raw_goal_acknowledgement, Mapping):
                raise ApprovalError(
                    "goal_acknowledgement_required",
                    "review must acknowledge the canonical goal and REVIEWED-SHA",
                )
            expected_goal_acknowledgement = {
                "goal_sha256": goal_context,
                "reviewed_sha": submission.head_sha,
                "policy_version": submission.policy_version,
                "policy_commit": dict(submission.trusted_context)["policy_commit"],
                "policy_hash": dict(submission.trusted_context)["policy_hash"],
                "required_ci_sha256": dict(submission.trusted_context)["required_ci_sha256"],
                "verdict": "PASS" if verdict is Verdict.APPROVE else "NEEDS_CHANGES",
                "reviewer_system_policy_version": REVIEWER_SYSTEM_POLICY_VERSION,
                "reviewer_system_policy_sha256": REVIEWER_SYSTEM_POLICY_SHA256,
            }
            if set(raw_goal_acknowledgement) != set(expected_goal_acknowledgement) or any(
                raw_goal_acknowledgement.get(key) != value
                for key, value in expected_goal_acknowledgement.items()
            ):
                raise ApprovalError(
                    "goal_acknowledgement_mismatch",
                    "review acknowledgement differs from goal, SHA, or verdict",
                )
            goal_acknowledgement = raw_goal_acknowledgement
        elif raw_goal_acknowledgement is not None:
            raise ApprovalError(
                "goal_acknowledgement_mismatch",
                "legacy submission has no goal to acknowledge",
            )
        worker_verification: WorkerVerification | None = None
        if (
            submission.risk_tier is RiskTier.SECURITY_GOVERNANCE
            or request.get("worker_verification") is not None
        ):
            worker_verification = self._worker_verification(
                request,
                expected_commit_sha=submission.head_sha,
                binding=WorkerAttestationBinding(
                    project_id=str(request["project_id"]),
                    submission_id=submission_id,
                    assignment_id=assignment.assignment_id,
                    candidate_id=assignment.assignment_id,
                    agent_principal_id=actor.principal_id,
                ),
            )
            checks.append(f"isolated-commit:{worker_verification.commit_sha}")
            evidence.append(f"isolated-output-sha256:{worker_verification.output_sha256}")
        attestation = self._approval.record_review(
            submission_id,
            assignment.assignment_id,
            acting=actor,
            head_sha=_full_sha(request, "head_sha"),
            verdict=verdict,
            findings=findings,
            checks=checks,
            evidence=evidence,
            limitations=limitations,
            request_id=_required_string(request, "request_id"),
            goal_sha256=(
                str(goal_acknowledgement["goal_sha256"])
                if goal_acknowledgement is not None
                else None
            ),
            reviewed_candidate_sha=(
                str(goal_acknowledgement["reviewed_sha"])
                if goal_acknowledgement is not None
                else None
            ),
            goal_acknowledgement_verdict=(
                str(goal_acknowledgement["verdict"]) if goal_acknowledgement is not None else None
            ),
            required_ci_sha256=(
                str(goal_acknowledgement["required_ci_sha256"])
                if goal_acknowledgement is not None
                else None
            ),
            policy_commit=(
                str(goal_acknowledgement["policy_commit"])
                if goal_acknowledgement is not None
                else None
            ),
            policy_hash=(
                str(goal_acknowledgement["policy_hash"])
                if goal_acknowledgement is not None
                else None
            ),
            reviewer_system_policy_version=(
                str(goal_acknowledgement["reviewer_system_policy_version"])
                if goal_acknowledgement is not None
                else None
            ),
            reviewer_system_policy_sha256=(
                str(goal_acknowledgement["reviewer_system_policy_sha256"])
                if goal_acknowledgement is not None
                else None
            ),
        )
        if worker_verification is not None:
            self._review_worker_verifications[attestation.attestation_id] = _jsonable(
                worker_verification
            )
        state = self._approval.state(submission_id)
        self._audit(
            "review.recorded",
            now,
            submission.repository_id,
            self._actor_claims(request),
            {
                "submission_id": submission_id,
                "assignment_id": assignment.assignment_id,
                "attestation_id": attestation.attestation_id,
                "head_sha": attestation.head_sha,
                "role": attestation.role.value,
                "verdict": attestation.verdict.value,
                "worker_verification": (
                    None
                    if worker_verification is None
                    else {
                        "commit_sha": worker_verification.commit_sha,
                        "producer_id": worker_verification.producer_id,
                        "output_sha256": worker_verification.output_sha256,
                    }
                ),
            },
        )
        return {
            "attestation": _jsonable(attestation),
            "state": state.value,
            "assignments": _jsonable(self._approval.assignments(submission_id, current_only=True)),
        }

    def adjudicate(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("adjudicate", request, self._adjudicate)

    def _adjudicate(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        submission_id = _required_string(request, "submission_id")
        submission = self._approval.submission(submission_id)
        self._validate_policy_for_submission(request, submission)
        action = request.get("action", "record" if "assignment_id" in request else "request")
        if action == "request":
            self._require_actor_role(self._actor_claims(request), {"proposer", "rollback"})
            assignment = self._approval.request_adjudication(
                submission_id,
                acting=actor,
                disputed_finding_ids=_string_sequence(
                    request, "disputed_finding_ids", required=True
                ),
                counterevidence=_string_sequence(request, "counterevidence", required=True),
            )
            if assignment is None:
                self._revoke_submission_assignment_credentials(submission_id, now)
                reasons = self._approval.human_escalation_reasons(submission_id)
                self._audit(
                    "adjudication.human_escalation_required",
                    now,
                    submission.repository_id,
                    self._actor_claims(request),
                    {
                        "submission_id": submission_id,
                        "head_sha": submission.head_sha,
                        "reasons": list(reasons),
                    },
                )
                return {
                    "state": SubmissionState.HUMAN_ESCALATION_REQUIRED.value,
                    "escalation_reasons": list(reasons),
                    "assignments": [],
                }
            self._audit(
                "adjudication.requested",
                now,
                submission.repository_id,
                self._actor_claims(request),
                {
                    "submission_id": submission_id,
                    "assignment_id": assignment.assignment_id,
                    "head_sha": assignment.head_sha,
                },
            )
            return {
                "assignment": _jsonable(assignment),
                "state": self._approval.state(submission_id).value,
            }
        if action != "record":
            raise ApprovalError("invalid_request", "adjudicate action must be request or record")
        assignment_id = _required_string(request, "assignment_id")
        assignment = self._assignment_actor(submission_id, assignment_id, actor)
        self._require_assignment_scope(request, assignment, actor)
        if assignment.purpose is not AssignmentPurpose.ADJUDICATION:
            raise ApprovalError("role_separation", "assignment cannot adjudicate")
        self._require_actor_role(self._actor_claims(request), {"adjudicator"})
        raw_decisions = request.get("decisions")
        if not isinstance(raw_decisions, Mapping) or not raw_decisions:
            raise ApprovalError("invalid_request", "decisions must be a non-empty object")
        try:
            decisions = {
                str(finding_id): AdjudicationDecision(str(decision))
                for finding_id, decision in raw_decisions.items()
            }
        except ValueError as exc:
            raise ApprovalError(
                "invalid_request", "adjudication decisions must be sustain or dismiss"
            ) from exc
        attestation = self._approval.record_adjudication(
            submission_id,
            assignment_id,
            acting=actor,
            head_sha=_full_sha(request, "head_sha"),
            decisions=decisions,
            request_id=_required_string(request, "request_id"),
        )
        self._audit(
            "adjudication.recorded",
            now,
            submission.repository_id,
            self._actor_claims(request),
            {
                "submission_id": submission_id,
                "assignment_id": assignment_id,
                "attestation_id": attestation.attestation_id,
                "head_sha": attestation.head_sha,
            },
        )
        return {
            "attestation": _jsonable(attestation),
            "state": self._approval.state(submission_id).value,
            "assignments": _jsonable(self._approval.assignments(submission_id, current_only=True)),
        }

    def authorize_merge(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("authorize_merge", request, self._authorize_merge)

    def _authorize_merge(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        submission_id, assignment, submission = self._governed_assignment(request, actor)
        if assignment.purpose is not AssignmentPurpose.INTEGRATION:
            raise ApprovalError("role_separation", "only an integration assignment may authorize")
        self._require_actor_role(self._actor_claims(request), {assignment.role.value})
        head_sha = _full_sha(request, "head_sha")
        target_sha = _full_sha(request, "target_sha")
        approved = request.get("approved", True)
        if not isinstance(approved, bool):
            raise ApprovalError("invalid_request", "approved must be boolean")
        if self._merge_gateway is None:
            raise ApprovalError(
                "git_host_unavailable",
                "merge candidate cannot be verified without Git-host gateway",
            )
        if self._approval.state(submission_id) is not SubmissionState.INTEGRATION_PENDING:
            raise ApprovalError(
                "integration_not_pending", "submission is not awaiting integration verification"
            )
        self._approval.preflight_integration(
            submission_id,
            assignment.assignment_id,
            acting=actor,
            head_sha=head_sha,
            target_sha=target_sha,
            prospective_merge_sha=head_sha,
        )
        policy = self._validate_policy_for_submission(request, submission)
        self._require_deployed_autonomous_stack(now, project_id=submission.repository_id)
        required_ci = self._require_autonomous_merge_contract(submission)
        candidate_state = self._merge_candidates.get(submission_id)
        if (
            candidate_state is None
            or candidate_state.get("candidate_id") != assignment.assignment_id
        ):
            candidate_request = MergeCandidateRequest(
                candidate_id=assignment.assignment_id,
                repository_id=submission.repository_id,
                target_branch=submission.target_branch,
                head_sha=head_sha,
                target_sha=target_sha,
                policy_version=submission.policy_version,
                policy_commit=str(policy["policy_commit"]),
                policy_hash=str(policy["policy_hash"]),
            )
            try:
                candidate = self._merge_gateway.construct_candidate(candidate_request)
            except TargetMovedError as exc:
                self._reconcile_target_move_sha(
                    submission_id,
                    assignment,
                    submission,
                    exc.observed_target_sha,
                    actor_claims=self._actor_claims(request),
                    now=now,
                )
            except Exception as exc:
                raise ApprovalError(
                    "git_host_unavailable", "Git-host candidate construction failed closed"
                ) from exc
            if isinstance(candidate, VerifiedMergeCandidate) and candidate.target_sha != target_sha:
                self._reconcile_target_move(
                    submission_id,
                    assignment,
                    submission,
                    candidate,
                    actor_claims=self._actor_claims(request),
                    now=now,
                )
            self._validate_merge_candidate(
                candidate,
                assignment_id=assignment.assignment_id,
                submission=submission,
                head_sha=head_sha,
                target_sha=target_sha,
                require_evidence=False,
            )
            self._merge_candidates[submission_id] = _jsonable(candidate)
            candidate_state = self._merge_candidates[submission_id]
            self._audit(
                "merge_candidate.constructed",
                now,
                submission.repository_id,
                self._actor_claims(request),
                {
                    "submission_id": submission_id,
                    "assignment_id": assignment.assignment_id,
                    "candidate_id": candidate.candidate_id,
                    "head_sha": candidate.head_sha,
                    "target_sha": candidate.target_sha,
                    "prospective_merge_sha": candidate.prospective_merge_sha,
                    "prospective_tree_sha": candidate.prospective_tree_sha,
                    "staging_ref": candidate.staging_ref,
                },
            )
        candidate = self._merge_candidate_from_state(candidate_state)
        self._validate_merge_candidate(
            candidate,
            assignment_id=assignment.assignment_id,
            submission=submission,
            head_sha=head_sha,
            target_sha=target_sha,
            require_evidence=False,
        )
        # Candidate construction is intentionally a separate successful phase.
        # The integration worker must fetch and verify this service-created
        # prospective commit before it can attest or authorize anything.
        if request.get("worker_verification") is None:
            self._audit(
                "merge_candidate.verification_requested",
                now,
                submission.repository_id,
                self._actor_claims(request),
                {
                    "submission_id": submission_id,
                    "assignment_id": assignment.assignment_id,
                    "candidate_id": candidate.candidate_id,
                    "prospective_merge_sha": candidate.prospective_merge_sha,
                    "prospective_tree_sha": candidate.prospective_tree_sha,
                },
            )
            return {
                "candidate": _jsonable(candidate),
                "verification_required": True,
                "state": self._approval.state(submission_id).value,
            }
        worker_verification = self._worker_verification(
            request,
            expected_commit_sha=candidate.prospective_merge_sha,
            binding=WorkerAttestationBinding(
                project_id=str(request["project_id"]),
                submission_id=submission_id,
                assignment_id=assignment.assignment_id,
                candidate_id=candidate.candidate_id,
                agent_principal_id=actor.principal_id,
            ),
        )
        publisher = getattr(self._merge_gateway, "publish_worker_verification", None)
        if publisher is not None:
            try:
                published = publisher(candidate, worker_verification)
            except Exception as exc:
                raise ApprovalError(
                    "git_host_unavailable",
                    "Git-host worker verification publication failed closed",
                ) from exc
            if published:
                self._audit(
                    "worker_verification.published",
                    now,
                    submission.repository_id,
                    self._actor_claims(request),
                    {
                        "submission_id": submission_id,
                        "assignment_id": assignment.assignment_id,
                        "candidate_id": candidate.candidate_id,
                        "commit_sha": worker_verification.commit_sha,
                        "producer_id": worker_verification.producer_id,
                        "output_sha256": worker_verification.output_sha256,
                    },
                )
        try:
            verified = self._merge_gateway.verify_candidate(candidate)
        except TargetMovedError as exc:
            self._reconcile_target_move_sha(
                submission_id,
                assignment,
                submission,
                exc.observed_target_sha,
                actor_claims=self._actor_claims(request),
                now=now,
            )
        except Exception as exc:
            if getattr(exc, "code", None) == "required_checks_incomplete":
                raise ApprovalError(
                    "verification_pending",
                    "required merge-candidate checks are not complete yet",
                ) from exc
            raise ApprovalError(
                "git_host_unavailable", "Git-host candidate verification failed closed"
            ) from exc
        if isinstance(verified, VerifiedMergeCandidate) and verified.target_sha != target_sha:
            self._reconcile_target_move(
                submission_id,
                assignment,
                submission,
                verified,
                actor_claims=self._actor_claims(request),
                now=now,
            )
        self._validate_merge_candidate(
            verified,
            assignment_id=assignment.assignment_id,
            submission=submission,
            head_sha=head_sha,
            target_sha=target_sha,
            require_evidence=True,
            expected=candidate,
        )
        if sorted(verified.check_app_ids) != sorted(required_ci):
            raise ApprovalError(
                "required_ci_mismatch",
                "merge candidate check names or app identities differ from protected policy",
            )
        expected_ci_results = {
            (name, app_id, verified.prospective_merge_sha, "success")
            for name, app_id in required_ci
        }
        if set(verified.check_results) != expected_ci_results:
            raise ApprovalError(
                "required_checks_incomplete",
                "required CI is not successful on the exact prospective merge SHA",
            )
        self._merge_candidates[submission_id] = _jsonable(verified)
        prospective_merge_sha = verified.prospective_merge_sha
        if not approved:
            self._approval.record_integration(
                submission_id,
                assignment.assignment_id,
                acting=actor,
                head_sha=head_sha,
                target_sha=target_sha,
                prospective_merge_sha=prospective_merge_sha,
                approved=False,
                checks=verified.checks,
                evidence=verified.evidence,
                worker_verification=worker_verification,
                request_id=_required_string(request, "request_id"),
            )
            raise AssertionError("record_integration rejection must raise")
        integration = self._approval.record_integration(
            submission_id,
            assignment.assignment_id,
            acting=actor,
            head_sha=head_sha,
            target_sha=target_sha,
            prospective_merge_sha=prospective_merge_sha,
            approved=True,
            checks=verified.checks,
            evidence=verified.evidence,
            worker_verification=worker_verification,
            request_id=_required_string(request, "request_id"),
        )
        authorization = self._approval.authorize_merge(
            submission_id,
            assignment.assignment_id,
            acting=actor,
            head_sha=head_sha,
            target_sha=target_sha,
            prospective_merge_sha=prospective_merge_sha,
        )
        self._merge_authorizations[authorization.authorization_id] = {
            "submission_id": submission_id,
            "assignment_id": assignment.assignment_id,
            "head_sha": authorization.head_sha,
            "target_sha": authorization.target_sha,
            "prospective_merge_sha": authorization.prospective_merge_sha,
            "candidate_id": verified.candidate_id,
            "prospective_tree_sha": verified.prospective_tree_sha,
            "staging_ref": verified.staging_ref,
            "goal_sha256": authorization.goal_sha256,
            "policy_version": submission.policy_version,
            "policy_commit": authorization.policy_commit,
            "policy_hash": authorization.policy_hash,
            "required_ci_sha256": authorization.required_ci_sha256,
            "required_check_apps": [list(item) for item in required_ci],
            "successful_check_results": [list(item) for item in sorted(verified.check_results)],
            "autonomous": authorization.autonomous,
            "pull_request_number": int(dict(submission.trusted_context)["pull_request_number"]),
            "pull_request_node_id": dict(submission.trusted_context)["pull_request_node_id"],
            "reviewer_system_policy_version": authorization.reviewer_system_policy_version,
            "reviewer_system_policy_sha256": authorization.reviewer_system_policy_sha256,
            "task_id": submission.task_id,
            "submission_kind": dict(submission.trusted_context)["submission_kind"],
            "coordination_metadata_paths": json.loads(
                dict(submission.trusted_context)["coordination_metadata_paths_json"]
            ),
            "claim_authority_sha256": dict(submission.trusted_context)["claim_authority_sha256"],
            "issued_at": _timestamp(authorization.issued_at),
            "expires_at": _timestamp(authorization.expires_at),
            "used_at": None,
        }
        self._audit(
            "merge.authorized",
            now,
            submission.repository_id,
            self._actor_claims(request),
            {
                "submission_id": submission_id,
                "assignment_id": assignment.assignment_id,
                "authorization_id": authorization.authorization_id,
                "head_sha": head_sha,
                "target_sha": target_sha,
                "prospective_merge_sha": prospective_merge_sha,
                "worker_verification": _jsonable(worker_verification),
            },
        )
        effect_source = self._capture_merge_effect_source(
            authorization.authorization_id,
            assignment,
            self._governance_audit[-1],
        )
        self._merge_authorizations[authorization.authorization_id][
            "effect_source"
        ] = effect_source
        self._merge_authorizations[authorization.authorization_id][
            "effect_source_sha256"
        ] = self._merge_effect_source_sha256(effect_source)
        return {
            "integration_attestation": _jsonable(integration),
            "authorization": _jsonable(authorization),
            "state": self._approval.state(submission_id).value,
        }

    def _live_watcher_sessions(
        self,
        now: datetime,
        *,
        verify_credential_authority: bool = True,
        authorized_witnesses: frozenset[tuple[str, str, str]] | None = None,
    ) -> list[JsonObject]:
        """Revalidate the original authenticated session; never infer identity from runtime."""

        live = []
        for session_id, proof in self._watcher_polls.items():
            seen = _parse_timestamp(proof["seen_at"])
            if not 0 <= (now - seen).total_seconds() <= self._watcher_lease_seconds:
                continue
            claims = proof["request"].get("_authenticated_actor", {})
            credential_id = (
                claims.get("credential_id") if isinstance(claims, Mapping) else None
            )
            witness = (session_id, str(proof["seen_at"]), str(credential_id))
            if authorized_witnesses is not None and witness not in authorized_witnesses:
                continue
            credential_expiry = (
                claims.get("credential_expires_at") if isinstance(claims, Mapping) else None
            )
            if credential_expiry is not None and (
                isinstance(credential_expiry, bool)
                or not isinstance(credential_expiry, int)
                or now.timestamp() >= credential_expiry
            ):
                continue
            try:
                actor = self._trusted_actor(proof["request"])
            except ApprovalError:
                continue
            if actor.session_id != session_id:
                continue
            if verify_credential_authority and self._watcher_credential_revoked is not None:
                try:
                    if self._watcher_credential_revoked(actor.credential_id):
                        continue
                except Exception:
                    continue  # A failed authority lookup cannot establish availability.
            if verify_credential_authority and self._watcher_credential_current is not None:
                try:
                    if self._watcher_credential_current(claims) is not True:
                        continue
                except Exception:
                    continue
            live.append({
                "project_id": proof["request"]["project_id"],
                "agent_principal_id": actor.principal_id,
                "session_id": actor.session_id,
                "runtime": actor.runtime,
                "seen_at": proof["seen_at"],
            })
        return sorted(live, key=lambda item: (item["agent_principal_id"], item["session_id"]))

    def _require_deployed_autonomous_stack(
        self,
        now: datetime,
        *,
        project_id: str | None = None,
        verify_credential_authority: bool = True,
        authorized_witnesses: frozenset[tuple[str, str, str]] | None = None,
    ) -> tuple[tuple[str, str, str], ...]:
        """Refuse autonomy until the production governance stack is live.

        Autonomous merge requires every deployed control at once: the Git-host
        merge gateway, the signed delivery outbox, its external-observation
        gateway, and a fresh authenticated receiver poll from every required
        principal, in addition to runtime coverage. Legacy tell/inbox channels
        are invisible to this gate by construction and can never satisfy it.
        """

        if self._merge_gateway is None:
            raise ApprovalError(
                "autonomous_stack_unavailable",
                "autonomous merge requires the Git-host merge gateway",
            )
        if not self._delivery_outbox.available:
            raise ApprovalError(
                "autonomous_stack_unavailable",
                "autonomous merge requires the signed delivery outbox",
            )
        if not self._delivery_outbox.gatewayed:
            raise ApprovalError(
                "autonomous_stack_unavailable",
                "autonomous merge requires the external-observation delivery gateway",
            )
        live = [
            item
            for item in self._live_watcher_sessions(
                now,
                verify_credential_authority=verify_credential_authority,
                authorized_witnesses=authorized_witnesses,
            )
            if project_id is None or item["project_id"] == project_id
        ]
        if not self._autonomous_watcher_principals:
            raise ApprovalError(
                "autonomous_stack_unavailable", "autonomous watcher principals are not configured",
            )
        for principal_id in self._autonomous_watcher_principals:
            if not any(item["agent_principal_id"] == principal_id for item in live):
                raise ApprovalError(
                    "autonomous_stack_unavailable",
                    f"autonomous merge requires a live watcher for principal {principal_id}",
                )
        for runtime in self._autonomous_watcher_runtimes:
            if not any(item["runtime"] == runtime for item in live):
                raise ApprovalError(
                    "autonomous_stack_unavailable",
                    f"autonomous merge requires a live {runtime} runtime watcher lease",
                )
        return tuple(
            sorted(
                (
                    item["session_id"],
                    item["seen_at"],
                    self._watcher_polls[item["session_id"]]["request"][
                        "_authenticated_actor"
                    ]["credential_id"],
                )
                for item in live
            )
        )

    @staticmethod
    def _require_autonomous_merge_contract(
        submission: Submission,
    ) -> tuple[tuple[str, str], ...]:
        context = dict(submission.trusted_context)
        required_fields = {
            "submission_kind",
            "goal_contract_sha256",
            "goal_contract_json",
            "writer_goal_acknowledgement_json",
            "required_ci_sha256",
            "required_ci_json",
            "successful_ci_json",
            "escalation_reasons_json",
            "pull_request_number",
            "pull_request_node_id",
            "reviewer_system_policy_version",
            "reviewer_system_policy_sha256",
            "coordination_metadata_paths_json",
            "claim_authority_json",
            "claim_authority_sha256",
        }
        if not required_fields <= set(context):
            raise ApprovalError(
                "human_escalation_required",
                "legacy or incomplete goal records cannot authorize autonomous merge",
            )
        try:
            goal = json.loads(context["goal_contract_json"])
            writer = json.loads(context["writer_goal_acknowledgement_json"])
            required_raw = json.loads(context["required_ci_json"])
            successful = json.loads(context["successful_ci_json"])
            escalations = json.loads(context["escalation_reasons_json"])
            coordination_metadata_paths = json.loads(context["coordination_metadata_paths_json"])
            claim_authority = canonical_claim_authority(json.loads(context["claim_authority_json"]))
            canonical_goal(goal)
        except (ClaimAuthorityError, GoalContractError, TypeError, ValueError) as exc:
            raise ApprovalError(
                "invalid_goal_contract", "persisted goal context is malformed"
            ) from exc
        if goal_digest(goal) != context["goal_contract_sha256"]:
            raise ApprovalError("invalid_goal_contract", "persisted goal digest is inconsistent")
        if (
            not isinstance(claim_authority, dict)
            or claim_authority_digest(claim_authority) != context["claim_authority_sha256"]
        ):
            raise ApprovalError(
                "claim_authority_mismatch",
                "persisted service claim authority is malformed",
            )
        expected_coordination_path = f".agents/tasks/{submission.task_id}.json"
        if coordination_metadata_paths not in ([], [expected_coordination_path]) or any(
            path not in submission.paths for path in coordination_metadata_paths
        ):
            raise ApprovalError(
                "invalid_goal_contract",
                "persisted coordination metadata binding is malformed",
            )
        submission_kind = context["submission_kind"]
        if submission_kind not in {"implementation", "task_proposal"}:
            raise ApprovalError("invalid_goal_contract", "persisted submission kind is malformed")
        if submission_kind == "task_proposal" and (
            list(submission.paths) != [expected_coordination_path]
            or coordination_metadata_paths != [expected_coordination_path]
        ):
            raise ApprovalError(
                "invalid_goal_contract",
                "task proposal no longer has its exact task-only binding",
            )
        try:
            pull_request_number = int(context["pull_request_number"])
        except (TypeError, ValueError) as exc:
            raise ApprovalError(
                "invalid_goal_contract", "persisted pull-request binding is malformed"
            ) from exc
        if pull_request_number <= 0 or not context["pull_request_node_id"]:
            raise ApprovalError(
                "invalid_goal_contract", "persisted pull-request binding is malformed"
            )
        if submission.risk_tier is RiskTier.SECURITY_GOVERNANCE:
            raise ApprovalError(
                "human_escalation_required",
                "security or governance changes require human escalation",
            )
        try:
            escalation_values = validate_escalations(escalations)
        except GoalContractError as exc:
            raise ApprovalError("invalid_goal_contract", str(exc)) from exc
        if escalation_values:
            raise ApprovalError(
                "human_escalation_required",
                f"autonomous merge escalation required: {', '.join(escalation_values)}",
            )
        if not submission.proposer.vendor:
            raise ApprovalError(
                "vendor_provenance_required", "writer vendor is not service-verified"
            )
        expected_writer = {
            "submission_kind": submission_kind,
            "goal_sha256": context["goal_contract_sha256"],
            "head_sha": submission.head_sha,
            "base_sha": submission.base_sha,
            "target_sha": submission.target_sha,
            "target_branch": submission.target_branch,
            "policy_version": submission.policy_version,
            "policy_commit": context["policy_commit"],
            "policy_hash": context["policy_hash"],
            "required_ci_sha256": context["required_ci_sha256"],
            "claim_authority_sha256": context["claim_authority_sha256"],
            "writer_principal_id": submission.proposer.principal_id,
            "writer_runtime": submission.proposer.runtime,
            "writer_model": submission.proposer.model,
            "writer_model_family": submission.proposer.model_family,
            "writer_vendor": submission.proposer.vendor,
            "reviewer_system_policy_version": REVIEWER_SYSTEM_POLICY_VERSION,
            "reviewer_system_policy_sha256": REVIEWER_SYSTEM_POLICY_SHA256,
            "verdict": "ACKNOWLEDGED",
        }
        if (
            context["reviewer_system_policy_version"] != REVIEWER_SYSTEM_POLICY_VERSION
            or context["reviewer_system_policy_sha256"] != REVIEWER_SYSTEM_POLICY_SHA256
        ):
            raise ApprovalError(
                "reviewer_policy_binding_mismatch",
                "persisted reviewer system policy is not the running reviewed policy",
            )
        if not isinstance(writer, dict) or writer != expected_writer:
            raise ApprovalError(
                "goal_acknowledgement_mismatch", "writer acknowledgement is not current"
            )
        if not isinstance(required_raw, list) or not all(
            isinstance(item, list)
            and len(item) == 2
            and all(isinstance(value, str) and value for value in item)
            for item in required_raw
        ):
            raise ApprovalError("invalid_required_ci", "persisted required CI is malformed")
        required = tuple((item[0], item[1]) for item in required_raw)
        required_json = canonical_json(sorted([list(item) for item in required]))
        if (
            not required
            or len(set(required)) != len(required)
            or hashlib.sha256(required_json.encode()).hexdigest() != context["required_ci_sha256"]
        ):
            raise ApprovalError("invalid_required_ci", "persisted required CI digest mismatches")
        expected_success = sorted(
            [[name, app_id, submission.head_sha, "success"] for name, app_id in required]
        )
        if successful != expected_success:
            raise ApprovalError(
                "required_checks_incomplete", "candidate required CI is stale or incomplete"
            )
        return required

    def record_merge(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("record_merge", request, self._record_merge)

    def _require_current_claim_authority(self, submission: Submission) -> Mapping[str, Any]:
        """Recheck the persisted service claim and handoff at merge time."""

        context = dict(submission.trusted_context)
        try:
            authority = canonical_claim_authority(json.loads(context["claim_authority_json"]))
        except (ClaimAuthorityError, KeyError, TypeError, ValueError) as exc:
            raise ApprovalError(
                "claim_authority_mismatch", "service claim authority is unavailable"
            ) from exc
        if not isinstance(authority, dict):
            raise ApprovalError("claim_authority_mismatch", "service claim authority is malformed")
        if claim_authority_digest(authority) != context.get("claim_authority_sha256"):
            raise ApprovalError(
                "claim_authority_mismatch", "service claim authority digest changed"
            )
        state = self._coordination.export_state()
        claim = state.get("claims", {}).get(f"{submission.repository_id}\0{submission.task_id}")
        handoffs = state.get("handoffs", [])
        matching_handoffs = [
            item
            for item in handoffs
            if isinstance(item, Mapping) and item.get("handoff_id") == authority.get("handoff_id")
        ]
        if not isinstance(claim, Mapping) or len(matching_handoffs) != 1:
            raise ApprovalError(
                "claim_authority_mismatch", "service claim or handoff is no longer current"
            )
        handoff = matching_handoffs[0]
        paths = handoff.get("changed_paths")
        paths_json = canonical_json(sorted(paths)) if isinstance(paths, list) else ""
        expected = {
            "schema_version": "1",
            "authority": "service-database",
            "project_id": submission.repository_id,
            "task_id": submission.task_id,
            "claim_id": claim.get("claim_id"),
            "claim_version": f"fencing:{claim.get('fencing_token')}",
            "fencing_token": claim.get("fencing_token"),
            "lease_expires_at": claim.get("lease_expires_at"),
            "handoff_id": handoff.get("handoff_id"),
            "handoff_commit_sha": handoff.get("commit_sha"),
            "handoff_paths_sha256": hashlib.sha256(paths_json.encode()).hexdigest(),
            "status": claim.get("status"),
            "agent_principal_id": claim.get("agent_principal_id"),
            "session_id": claim.get("session_id"),
            "runtime": authority.get("runtime"),
            "vendor": authority.get("vendor"),
            "claimed_at": claim.get("claimed_at"),
        }
        handoff_binding = {
            "project_id": submission.repository_id,
            "task_id": submission.task_id,
            "claim_id": claim.get("claim_id"),
            "fencing_token": claim.get("fencing_token"),
            "handoff_id": handoff.get("handoff_id"),
            "session_id": claim.get("session_id"),
            "agent_principal_id": claim.get("agent_principal_id"),
            "commit_sha": submission.head_sha,
        }
        if (
            expected != authority
            or any(handoff.get(field) != value for field, value in handoff_binding.items())
            or claim.get("handoff_id") != handoff.get("handoff_id")
            or claim.get("status") != "handed_off"
        ):
            raise ApprovalError(
                "claim_authority_mismatch",
                "service claim CAS or handoff lineage changed before merge",
            )
        try:
            return canonical_claim_authority(authority)
        except ClaimAuthorityError as exc:
            raise ApprovalError(
                "claim_handoff_mismatch", "service claim authority is malformed"
            ) from exc

    def _record_merge(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        submission_id, assignment, submission = self._governed_assignment(request, actor)
        if assignment.purpose is not AssignmentPurpose.INTEGRATION:
            raise ApprovalError("role_separation", "only an integration assignment may merge")
        self._require_actor_role(self._actor_claims(request), {assignment.role.value})
        if self._merge_gateway is None:
            raise ApprovalError("git_host_unavailable", "merge requires the Git-host gateway")
        authorization_id = _required_string(request, "authorization_id")
        metadata = self._merge_authorizations.get(authorization_id)
        if not isinstance(metadata, Mapping):
            raise ApprovalError("authorization_invalid", "authorization is not registered")
        if (
            metadata.get("submission_id") != submission_id
            or metadata.get("assignment_id") != assignment.assignment_id
        ):
            raise ApprovalError("authorization_invalid", "authorization scope does not match")
        policy = self._validate_policy_for_submission(request, submission)
        self._require_deployed_autonomous_stack(now, project_id=submission.repository_id)
        required_ci = self._require_autonomous_merge_contract(submission)
        context = dict(submission.trusted_context)
        claim_authority = self._require_current_claim_authority(submission)
        expected_metadata = {
            "goal_sha256": context["goal_contract_sha256"],
            "policy_version": submission.policy_version,
            "policy_commit": str(policy["policy_commit"]),
            "policy_hash": str(policy["policy_hash"]),
            "required_ci_sha256": context["required_ci_sha256"],
            "required_check_apps": [list(item) for item in required_ci],
            "autonomous": True,
            "pull_request_number": int(context["pull_request_number"]),
            "pull_request_node_id": context["pull_request_node_id"],
            "reviewer_system_policy_version": context["reviewer_system_policy_version"],
            "reviewer_system_policy_sha256": context["reviewer_system_policy_sha256"],
            "task_id": submission.task_id,
            "submission_kind": context["submission_kind"],
            "coordination_metadata_paths": json.loads(context["coordination_metadata_paths_json"]),
            "claim_authority_sha256": context["claim_authority_sha256"],
        }
        if any(metadata.get(key) != value for key, value in expected_metadata.items()):
            raise ApprovalError(
                "authorization_invalid",
                "merge authorization lost its exact goal, policy, or CI binding",
            )
        raw_results = metadata.get("successful_check_results")
        if not isinstance(raw_results, list) or not all(
            isinstance(item, list)
            and len(item) == 4
            and all(isinstance(value, str) for value in item)
            for item in raw_results
        ):
            raise ApprovalError("authorization_invalid", "authorized CI results are malformed")
        successful_results = tuple((item[0], item[1], item[2], item[3]) for item in raw_results)
        expected_results = {
            (name, app_id, str(metadata["prospective_merge_sha"]), "success")
            for name, app_id in required_ci
        }
        if set(successful_results) != expected_results:
            raise ApprovalError(
                "required_checks_incomplete",
                "authorized CI is not exact for the prospective merge SHA",
            )
        self._approval.preflight_merge(
            submission_id,
            authorization_id,
            assignment.assignment_id,
            acting=actor,
            observed_head_sha=str(metadata["head_sha"]),
            observed_target_sha=str(metadata["target_sha"]),
            prospective_merge_sha=str(metadata["prospective_merge_sha"]),
        )

        def require_live_execution_authority() -> None:
            fresh_evidence: Mapping[str, Any] = request["_service_policy_evidence"]
            service_guard = getattr(self, "_service_pre_cas_guard", None)
            service_evidence_refreshed = callable(service_guard)
            if callable(service_guard):
                try:
                    resolved = service_guard()
                except Exception as exc:
                    raise ApprovalError(
                        "pre_cas_authority_changed",
                        "current credential or policy authority changed before CAS",
                    ) from exc
                if not isinstance(resolved, Mapping):
                    raise ApprovalError(
                        "service_policy_evidence_required",
                        "pre-CAS authority did not return current policy evidence",
                    )
                fresh_evidence = resolved
            fresh_request = {**request, "_service_policy_evidence": fresh_evidence}
            fresh_actor = self._trusted_actor(fresh_request)
            if fresh_actor != actor:
                raise ApprovalError(
                    "assignment_identity_mismatch",
                    "pre-CAS actor differs from the authenticated integrator",
                )
            _, fresh_assignment, fresh_submission = self._governed_assignment(
                fresh_request, fresh_actor
            )
            fresh_policy = self._validate_policy_for_submission(
                fresh_request, fresh_submission
            )
            checked_watcher_witnesses = self._require_deployed_autonomous_stack(
                self._now(), project_id=fresh_submission.repository_id
            )
            fresh_claim_authority = self._require_current_claim_authority(
                fresh_submission
            )
            try:
                fresh_claim_sha256 = claim_authority_digest(fresh_claim_authority)
            except ClaimAuthorityError as exc:
                raise ApprovalError(
                    "claim_authority_mismatch",
                    "pre-CAS claim authority is malformed",
                ) from exc
            if fresh_claim_sha256 != context["claim_authority_sha256"]:
                raise ApprovalError(
                    "claim_authority_mismatch",
                    "pre-CAS claim authority changed",
                )
            final_service_guard = getattr(self, "_service_final_cas_guard", None)
            if service_evidence_refreshed and not callable(final_service_guard):
                raise ApprovalError(
                    "pre_cas_authority_changed",
                    "final credential authority is unavailable before CAS",
                )
            if callable(final_service_guard):
                try:
                    final_service_guard()
                except Exception as exc:
                    raise ApprovalError(
                        "pre_cas_authority_changed",
                        "current credential authority changed before CAS",
                    ) from exc

            # No authority I/O may follow this point. Re-evaluate every local
            # lease against one time sampled after the final credential query.
            final_now = self._now()
            verified_at = fresh_policy.get("verified_at")
            expires_at = fresh_policy.get("expires_at")
            epoch = final_now.timestamp()
            if service_evidence_refreshed and (
                type(verified_at) is not int
                or type(expires_at) is not int
                or not 0 <= epoch - verified_at <= 300
                or not verified_at < expires_at <= verified_at + 300
                or epoch >= expires_at
            ):
                raise ApprovalError(
                    "invalid_policy_evidence",
                    "pre-CAS policy evidence is stale or expired",
                )
            final_actor = self._trusted_actor(fresh_request)
            if final_actor != actor:
                raise ApprovalError(
                    "assignment_identity_mismatch",
                    "pre-CAS actor differs from the authenticated integrator",
                )
            self._require_deployed_autonomous_stack(
                final_now,
                project_id=fresh_submission.repository_id,
                verify_credential_authority=False,
                authorized_witnesses=frozenset(checked_watcher_witnesses),
            )
            self._approval.preflight_merge(
                submission_id,
                authorization_id,
                fresh_assignment.assignment_id,
                acting=final_actor,
                observed_head_sha=str(metadata["head_sha"]),
                observed_target_sha=str(metadata["target_sha"]),
                prospective_merge_sha=str(metadata["prospective_merge_sha"]),
            )

        execution_request = MergeExecutionRequest(
            candidate_id=str(metadata["candidate_id"]),
            repository_id=submission.repository_id,
            target_branch=submission.target_branch,
            head_sha=str(metadata["head_sha"]),
            target_sha=str(metadata["target_sha"]),
            prospective_merge_sha=str(metadata["prospective_merge_sha"]),
            prospective_tree_sha=str(metadata["prospective_tree_sha"]),
            staging_ref=str(metadata["staging_ref"]),
            authorization_id=authorization_id,
            goal_sha256=context["goal_contract_sha256"],
            policy_version=submission.policy_version,
            policy_commit=str(policy["policy_commit"]),
            policy_hash=str(policy["policy_hash"]),
            required_ci_sha256=context["required_ci_sha256"],
            required_check_apps=required_ci,
            successful_check_results=successful_results,
            pull_request_number=int(context["pull_request_number"]),
            pull_request_node_id=context["pull_request_node_id"],
            reviewer_system_policy_version=context["reviewer_system_policy_version"],
            reviewer_system_policy_sha256=context["reviewer_system_policy_sha256"],
            task_id=submission.task_id,
            coordination_metadata_paths=tuple(
                json.loads(context["coordination_metadata_paths_json"])
            ),
            claim_authority=claim_authority,
            claim_authority_sha256=context["claim_authority_sha256"],
            submission_kind=context["submission_kind"],
            pre_cas_guard=require_live_execution_authority,
        )
        try:
            observed = self._merge_gateway.merge(execution_request)
        except TargetMovedError as exc:
            self._reconcile_target_move_sha(
                submission_id,
                assignment,
                submission,
                exc.observed_target_sha,
                actor_claims=self._actor_claims(request),
                now=now,
                authorization_id=authorization_id,
            )
        except ApprovalError:
            raise
        except Exception as exc:
            raise ApprovalError("git_host_unavailable", "Git-host merge failed closed") from exc
        if not isinstance(observed, MergeExecutionResult):
            raise ApprovalError(
                "invalid_git_host_result", "Git-host gateway returned an invalid merge result"
            )
        atomic_result_binding = (
            observed.goal_sha256,
            observed.policy_commit,
            observed.policy_hash,
            observed.required_ci_sha256,
            tuple(sorted(observed.required_check_apps)),
            tuple(sorted(observed.successful_check_results)),
            observed.pull_request_number,
            observed.pull_request_node_id,
            observed.reviewer_system_policy_version,
            observed.reviewer_system_policy_sha256,
            observed.task_id,
            observed.submission_kind,
            tuple(observed.coordination_metadata_paths),
            observed.claim_authority_sha256,
        )
        expected_atomic_binding = (
            context["goal_contract_sha256"],
            str(policy["policy_commit"]),
            str(policy["policy_hash"]),
            context["required_ci_sha256"],
            tuple(sorted(required_ci)),
            tuple(sorted(successful_results)),
            int(context["pull_request_number"]),
            context["pull_request_node_id"],
            context["reviewer_system_policy_version"],
            context["reviewer_system_policy_sha256"],
            submission.task_id,
            context["submission_kind"],
            tuple(json.loads(context["coordination_metadata_paths_json"])),
            context["claim_authority_sha256"],
        )
        if atomic_result_binding != expected_atomic_binding:
            raise ApprovalError(
                "required_ci_mismatch",
                "Git host did not atomically confirm the authorized goal, policy, and CI",
            )
        if observed.observed_target_sha != str(metadata["target_sha"]):
            moved_target = observed.observed_target_sha.lower()
            if not _SHA_RE.fullmatch(moved_target):
                raise ApprovalError(
                    "invalid_git_host_result", "Git-host returned an invalid target SHA"
                )
            self._reconcile_target_move_sha(
                submission_id,
                assignment,
                submission,
                moved_target,
                actor_claims=self._actor_claims(request),
                now=now,
                authorization_id=authorization_id,
            )
        merge = self._approval.record_merge(
            submission_id,
            authorization_id,
            assignment.assignment_id,
            acting=actor,
            observed_head_sha=observed.observed_head_sha,
            observed_target_sha=observed.observed_target_sha,
            merge_commit_sha=observed.merge_commit_sha,
        )
        metadata["used_at"] = _timestamp(now)
        self._recorded_merges[submission_id] = merge.merge_id
        self._latest_merges[
            self._latest_merge_key(submission.repository_id, submission.target_branch)
        ] = merge.merge_id
        self._audit(
            "merge.recorded",
            now,
            submission.repository_id,
            self._actor_claims(request),
            {
                "submission_id": submission_id,
                "merge_id": merge.merge_id,
                "merge_commit_sha": merge.merge_commit_sha,
                "authorization_id": merge.authorization_id,
            },
        )
        return {
            "merge": _jsonable(merge),
            "state": self._approval.state(submission_id).value,
            "assignments": _jsonable(self._approval.assignments(submission_id, current_only=True)),
        }

    def authorize_revert(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("authorize_revert", request, self._authorize_revert)

    def _authorize_revert(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        submission_id, assignment, submission = self._governed_assignment(request, actor)
        if assignment.purpose is not AssignmentPurpose.MONITOR:
            raise ApprovalError("role_separation", "only the assigned monitor may signal revert")
        self._require_actor_role(self._actor_claims(request), {"monitor"})
        try:
            signal = MonitorSignal(_required_string(request, "signal"))
        except ValueError as exc:
            raise ApprovalError("invalid_request", "unknown monitor signal") from exc
        gateway = self._monitor_signal_gateway
        if gateway is None:
            raise ApprovalError(
                "monitor_verifier_unavailable",
                "post-merge signals require a trusted monitor gateway",
            )
        input_bundle = self._approval.assignment_input_bundle(
            submission_id, assignment.assignment_id
        )
        workflow = input_bundle.get("workflow")
        policy = input_bundle.get("policy")
        merge = workflow.get("merge") if isinstance(workflow, Mapping) else None
        if not isinstance(merge, Mapping) or not isinstance(policy, Mapping):
            raise ApprovalError(
                "invalid_state", "monitor assignment lacks an immutable merge or policy subject"
            )
        subject_fields = (
            "merge_id",
            "previous_target_sha",
            "head_sha",
            "merge_commit_sha",
        )
        if any(
            not isinstance(merge.get(field), str) or not merge.get(field)
            for field in subject_fields
        ) or any(
            not isinstance(policy.get(field), str) or not policy.get(field)
            for field in ("version", "commit", "hash")
        ):
            raise ApprovalError("invalid_state", "monitor subject binding is malformed")
        verification_request = MonitorVerificationRequest(
            organization_id=submission.organization_id,
            project_id=submission.repository_id,
            submission_id=submission_id,
            merge_id=str(merge["merge_id"]),
            target_branch=submission.target_branch,
            previous_target_sha=str(merge["previous_target_sha"]),
            head_sha=str(merge["head_sha"]),
            merge_commit_sha=str(merge["merge_commit_sha"]),
            policy_version=str(policy["version"]),
            policy_commit=str(policy["commit"]),
            policy_hash=str(policy["hash"]),
            claimed_signal=signal,
        )
        latest_merge_id = self._latest_merges.get(
            self._latest_merge_key(submission.repository_id, submission.target_branch)
        )
        if latest_merge_id is None:
            raise ApprovalError(
                "invalid_state", "monitor subject has no latest governed merge index"
            )
        if latest_merge_id != verification_request.merge_id:
            raise ApprovalError(
                "monitor_superseded",
                "monitor assignment is not for the latest governed merge on the target branch",
            )
        try:
            verified = gateway.verify_monitor_signal(verification_request)
        except Exception as exc:
            if getattr(exc, "code", None) == "post_merge_signal_pending":
                raise ApprovalError(
                    "verification_pending",
                    "trusted post-merge signal verification is not complete yet",
                ) from exc
            raise ApprovalError(
                "monitor_verification_failed",
                "trusted post-merge signal verification failed closed",
            ) from exc
        if not isinstance(verified, VerifiedMonitorSignal):
            raise ApprovalError(
                "invalid_monitor_verification",
                "monitor gateway returned an invalid result",
            )
        expected_subject = (
            verification_request.organization_id,
            verification_request.project_id,
            verification_request.submission_id,
            verification_request.merge_id,
            verification_request.target_branch,
            verification_request.previous_target_sha,
            verification_request.head_sha,
            verification_request.merge_commit_sha,
            verification_request.policy_version,
            verification_request.policy_commit,
            verification_request.policy_hash,
            verification_request.claimed_signal,
        )
        observed_subject = (
            verified.organization_id,
            verified.project_id,
            verified.submission_id,
            verified.merge_id,
            verified.target_branch,
            verified.previous_target_sha,
            verified.head_sha,
            verified.merge_commit_sha,
            verified.policy_version,
            verified.policy_commit,
            verified.policy_hash,
            verified.signal,
        )
        if observed_subject != expected_subject:
            raise ApprovalError(
                "monitor_verification_mismatch",
                "trusted post-merge result differs from the exact monitor subject or signal",
            )
        evidence = verified.evidence
        if (
            not isinstance(evidence, tuple)
            or not 1 <= len(evidence) <= 32
            or len(set(evidence)) != len(evidence)
            or not all(
                isinstance(item, str)
                and item.strip()
                and item == item.strip()
                and len(item) <= 1024
                for item in evidence
            )
        ):
            raise ApprovalError(
                "invalid_monitor_verification",
                "trusted monitor evidence must be a minimized non-empty string tuple",
            )
        attestation = self._approval.record_monitor_signal(
            submission_id,
            assignment.assignment_id,
            acting=actor,
            signal=verified.signal,
            evidence=evidence,
            request_id=_required_string(request, "request_id"),
        )
        rollback = [
            item
            for item in self._approval.assignments(submission_id, current_only=True)
            if item.purpose is AssignmentPurpose.ROLLBACK
        ]
        state = self._approval.state(submission_id)
        destructive_escalation = (
            verified.signal.qualifies_for_rollback
            and state is SubmissionState.HUMAN_ESCALATION_REQUIRED
        )
        if destructive_escalation:
            self._revoke_submission_assignment_credentials(submission_id, now)
        self._audit(
            ("monitor.human_escalation_required" if destructive_escalation else "monitor.healthy"),
            now,
            submission.repository_id,
            self._actor_claims(request),
            {
                "submission_id": submission_id,
                "assignment_id": assignment.assignment_id,
                "merge_id": attestation.merge_id,
                "signal": verified.signal.value,
                "rollback_assignment_id": rollback[0].assignment_id if rollback else None,
                "escalation_reasons": (["destructive_action"] if destructive_escalation else []),
            },
        )
        return {
            "monitor_attestation": _jsonable(attestation),
            "revert_authorized": False,
            "rollback_assignment": _jsonable(rollback[0]) if rollback else None,
            "state": state.value,
            "escalation_reasons": (
                list(self._approval.human_escalation_reasons(submission_id))
                if destructive_escalation
                else []
            ),
        }

    # -- Optional SPEC CLI extensions -----------------------------------

    @staticmethod
    def _supports_merge_resume(request: Mapping[str, Any]) -> bool:
        value = request.get("resume_merge", False)
        if not isinstance(value, bool):
            raise ApprovalError("invalid_request", "resume_merge must be boolean")
        return value

    def _assignment_work(self, assignment: Assignment, *, resume_merge: bool) -> JsonObject | None:
        if self._submission_delivery_blocked(assignment.submission_id):
            return None
        stage = self._approval.assignment_work_stage(
            assignment.submission_id, assignment.assignment_id
        )
        if stage is None or (stage == "record_merge" and not resume_merge):
            return None
        if stage == "record_merge":
            authorization = self._approval.merge_resume_authorization(
                assignment.submission_id, assignment.assignment_id
            )
            metadata = self._merge_authorizations.get(authorization.authorization_id)
            if not isinstance(metadata, Mapping) or (
                metadata.get("assignment_id") != assignment.assignment_id
                or metadata.get("submission_id") != assignment.submission_id
                or metadata.get("used_at") is not None
            ):
                return None
            return {"operation": stage, "authorization": _jsonable(authorization)}
        return {"operation": stage}

    def _acceptance_work(
        self, request: Mapping[str, Any], actor: AgentIdentity,
    ) -> tuple[Assignment, JsonObject]:
        submission_id = _required_string(request, "submission_id")
        assignment_id = _required_string(request, "assignment_id")
        if self._has_assignment_delivery(request):
            selected = self._resolve_assignment_delivery(request, actor, self._now())
            if selected["status"] == "resolved":
                raise ApprovalError("assignment_delivery_resolved", "delivery work is no longer actionable")
            if (selected["intent"]["assignment_id"] != assignment_id
                    or selected["intent"]["submission_id"] != submission_id):
                raise ApprovalError("assignment_delivery_mismatch", "acceptance differs from delivery work")
        self._validate_policy_for_submission(request, self._approval.submission(submission_id))
        matches = [
            item for item in self._approval.assignments(submission_id, current_only=True)
            if item.assignment_id == assignment_id
        ]
        if not matches:
            raise ApprovalError("unknown_or_stale_assignment", assignment_id)
        assignment = matches[0]
        self._assert_assignment_principal(assignment, actor)
        self._require_actor_role(self._actor_claims(request), {assignment.role.value})
        work = self._assignment_work(
            assignment, resume_merge=self._supports_merge_resume(request)
        )
        if work is None:
            raise ApprovalError("assignment_terminal", "no supported live assignment work remains")
        return assignment, work

    @staticmethod
    def _has_assignment_delivery(request: Mapping[str, Any]) -> bool:
        fields = {"delivery_id", "delivery_signature"}.intersection(request)
        if fields and (len(fields) != 2 or any(
            not isinstance(request[name], str) or not request[name] for name in fields
        )):
            raise ApprovalError("invalid_request", "delivery ID and original signature are both required")
        return bool(fields)

    def assignment_next(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return a current service-selected assignment for the exact actor."""

        with self._lock:
            try:
                self._validate_request_fields("assignment_next", request)
                actor = self._trusted_actor(request)
                resume_merge = self._supports_merge_resume(request)
                selected_delivery = (
                    self._resolve_assignment_delivery(request, actor, self._now())
                    if self._has_assignment_delivery(request) else None
                )
                if selected_delivery is not None and selected_delivery["status"] == "resolved":
                    return self._response({"ok": True, "delivery_resolution": {
                        "delivery_id": selected_delivery["delivery_id"],
                        "obligation_id": selected_delivery["obligation_id"],
                        "outcome": "no_longer_actionable",
                        "reason": selected_delivery["resolution_reason"],
                    }})
                requested_role = request.get("role")
                if requested_role is not None and (
                    not isinstance(requested_role, str) or requested_role not in _CANONICAL_ROLES
                ):
                    raise ApprovalError("invalid_request", "role must be canonical")
                if requested_role is not None:
                    self._require_actor_role(self._actor_claims(request), {requested_role})
                submission_filter = request.get("submission_id")
                candidates: list[Assignment] = []
                for submission_id in self._submission_ids:
                    if (selected_delivery is not None
                            and submission_id != selected_delivery["intent"]["submission_id"]):
                        continue
                    if submission_filter is not None and submission_id != submission_filter:
                        continue
                    submission = self._approval.submission(submission_id)
                    try:
                        self._validate_policy_for_submission(request, submission)
                    except ApprovalError as exc:
                        if exc.code in {"organization_access_denied", "repository_access_denied"}:
                            continue
                        raise
                    self._reconcile_expired_assignments(
                        submission_id,
                        submission,
                        actor_claims=self._actor_claims(request),
                        now=self._now(),
                    )
                    for assignment in self._approval.assignments(submission_id, current_only=True):
                        if (selected_delivery is not None
                                and assignment.assignment_id != selected_delivery["intent"]["assignment_id"]):
                            continue
                        if assignment.identity.principal_id != actor.principal_id:
                            continue
                        if requested_role is not None and assignment.role.value != requested_role:
                            continue
                        self._assert_assignment_principal(assignment, actor)
                        if self._assignment_work(assignment, resume_merge=resume_merge) is None:
                            continue
                        accepted = self._accepted_assignments.get(assignment.assignment_id)
                        bound_to_live_session = isinstance(accepted, Mapping) and (
                            accepted.get("session_id") == actor.session_id
                            and accepted.get("parent_credential_id") == actor.credential_id
                        )
                        # A restarted worker must be able to rediscover its
                        # accepted assignment without broadening normal polling
                        # to already-bound work.
                        if (
                            accepted is not None
                            and bound_to_live_session
                            and not request.get("include_accepted")
                        ):
                            continue
                        self._require_actor_role(
                            self._actor_claims(request), {assignment.role.value}
                        )
                        candidates.append(assignment)
                self._sync_assignment_obligations(self._now())
                if not candidates:
                    return self._response(
                        _error("assignment_not_found", "no current assignment matches the actor")
                    )
                selected = min(candidates, key=lambda item: (item.issued_at, item.assignment_id))
                accepted = self._accepted_assignments.get(selected.assignment_id)
                rebind_required = isinstance(accepted, Mapping) and (
                    accepted.get("session_id") != actor.session_id
                    or accepted.get("parent_credential_id") != actor.credential_id
                )
                return self._response(
                    {
                        "ok": True,
                        "assignment": _jsonable(selected),
                        "input_bundle": _jsonable(
                            self._approval.assignment_input_bundle(
                                selected.submission_id, selected.assignment_id
                            )
                        ),
                        "accepted": accepted is not None,
                        "rebind_required": rebind_required,
                        "work": self._assignment_work(selected, resume_merge=resume_merge),
                    }
                )
            except ApprovalError as exc:
                return self._response(_error(exc.code, str(exc)))

    def assignment_accept(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("assignment_accept", request, self._assignment_accept)

    def _assignment_accept(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        submission_id = _required_string(request, "submission_id")
        submission = self._approval.submission(submission_id)
        assignment, work = self._acceptance_work(request, actor)
        accepted = self._accepted_assignments.get(assignment.assignment_id)
        recovering = False
        rebinding = False
        prior_credential_id: str | None = None
        prior: JsonObject | None = None
        self._assert_assignment_principal(assignment, actor)
        if accepted is not None:
            prior_credential_id = str(accepted.get("credential_id", ""))
            prior_candidate = self._assignment_credentials.get(prior_credential_id)
            if (
                not isinstance(prior_candidate, dict)
                or prior_candidate.get("revoked_at") is not None
            ):
                raise ApprovalError(
                    "credential_binding_conflict",
                    "the accepted assignment credential is missing or already revoked",
                )
            prior = prior_candidate
            expected = assignment.identity
            accepted_binding = {
                "assignment_id": assignment.assignment_id,
                "submission_id": submission_id,
                "agent_principal_id": expected.principal_id,
                "delegation_root_id": expected.delegation_root_id,
                "delegation_lineage": list(expected.delegation_lineage),
                "device_id": expected.device_id,
                "runtime": expected.runtime,
                "model": expected.model,
                "model_family": expected.model_family,
                "vendor": expected.vendor,
                "session_id": expected.session_id,
                "credential_id": expected.credential_id,
            }
            if any(accepted.get(field) != value for field, value in accepted_binding.items()):
                raise ApprovalError(
                    "credential_binding_conflict",
                    "accepted assignment state differs from approval authority",
                )
            same_live_binding = (
                actor.session_id == expected.session_id
                and actor.credential_id == accepted.get("parent_credential_id")
            )
            if same_live_binding:
                recovering = True
            else:
                rebinding = True
                if actor.session_id == expected.session_id:
                    raise ApprovalError(
                        "assignment_identity_mismatch",
                        "assignment rebind requires a distinct live session",
                    )
                coordination_state = self._coordination.export_state()
                old_session = coordination_state["sessions"].get(expected.session_id)
                old_session_live = False
                if isinstance(old_session, Mapping):
                    try:
                        old_expiry = _parse_timestamp(str(old_session.get("expires_at")))
                    except (TypeError, ValueError) as exc:
                        raise ApprovalError(
                            "invalid_state", "prior assignment session expiry is malformed"
                        ) from exc
                    old_session_live = (
                        old_session.get("status") == "active"
                        and now < old_expiry
                        and old_session.get("credential_id")
                        not in coordination_state["revoked_credentials"]
                    )
                if old_session_live:
                    raise ApprovalError(
                        "assignment_session_active",
                        "accepted assignment cannot move while its prior session is live",
                    )
        if recovering:
            assert accepted is not None
            replay_issuer = getattr(self._assignment_credential_issuer, "replay", None)
            if callable(replay_issuer):
                assert prior is not None and prior_credential_id is not None
                if (not self._has_assignment_delivery(request)
                        and accepted.get("accept_request_id") != request.get("request_id")):
                    raise ApprovalError("assignment_already_accepted", "exact acceptance replay is required")
                if not now < _parse_timestamp(str(prior["expires_at"])) <= assignment.expires_at:
                    raise ApprovalError("credential_expired", "original assignment credential expired")
                try:
                    replayed = replay_issuer(assignment, actor, prior, prior_credential_id, now)
                except Exception as exc:
                    raise ApprovalError("credential_replay_failed", "original credential cannot be reconstructed") from exc
                if (not isinstance(replayed, IssuedAssignmentCredential)
                        or replayed.credential_id != prior_credential_id
                        or replayed.expires_at != _parse_timestamp(str(prior["expires_at"]))
                        or not hmac.compare_digest(hashlib.sha256(replayed.token.encode()).hexdigest(),
                                                   str(prior["token_hash"]))):
                    raise ApprovalError("credential_replay_failed", "reconstructed credential differs from authority")
                return {
                    "assignment": _jsonable(assignment),
                    "input_bundle": _jsonable(self._approval.assignment_input_bundle(
                        submission_id, assignment.assignment_id)),
                    "credential": replayed.token, "credential_id": prior_credential_id,
                    "expires_at": prior["expires_at"], "acceptance": copy.deepcopy(accepted), "work": work,
                }
            if accepted.get("accept_request_id") != request.get("request_id"):
                raise ApprovalError(
                    "assignment_already_accepted",
                    "assignment recovery requires replaying the exact acceptance request",
                )
            if accepted.get("recovery_count", 0) >= 1:
                raise ApprovalError(
                    "credential_recovery_exhausted",
                    "the assignment credential's single recovery has already been used",
                )
        if self._assignment_credential_issuer is None:
            raise ApprovalError(
                "assignment_credential_issuer_unavailable",
                "assignment acceptance is disabled without a scoped credential issuer",
            )
        try:
            issued = self._assignment_credential_issuer(assignment, actor, now)
        except ApprovalError as exc:
            if exc.code == "required_checks_incomplete":
                raise ApprovalError(
                    "verification_pending",
                    "trusted submission checks are not complete yet",
                ) from exc
            raise
        except Exception as exc:
            raise ApprovalError(
                "assignment_credential_issue_failed",
                "service could not issue the assignment credential",
            ) from exc
        if not isinstance(issued, IssuedAssignmentCredential):
            raise ApprovalError(
                "invalid_assignment_credential",
                "assignment credential issuer returned an invalid record",
            )
        if not issued.token or not issued.credential_id:
            raise ApprovalError(
                "invalid_assignment_credential", "issued credential fields may not be empty"
            )
        if issued.credential_id == actor.credential_id:
            raise ApprovalError(
                "credential_not_scoped", "assignment credential must differ from polling credential"
            )
        if issued.credential_id in self._assignment_credentials:
            raise ApprovalError(
                "credential_binding_conflict", "assignment credential ID is already bound"
            )
        if (
            issued.expires_at.tzinfo is None
            or issued.expires_at.utcoffset() is None
            or not now < issued.expires_at <= assignment.expires_at
        ):
            raise ApprovalError(
                "invalid_assignment_credential",
                "assignment credential expiry must be live and no later than assignment expiry",
            )
        if recovering:
            assert accepted is not None and prior is not None and prior_credential_id is not None
            if hmac.compare_digest(
                hashlib.sha256(issued.token.encode()).hexdigest(),
                str(prior.get("token_hash", "")),
            ):
                raise ApprovalError(
                    "invalid_assignment_credential",
                    "credential recovery must rotate the opaque token material",
                )
            scoped = self._approval.replace_assignment_credential(
                submission_id,
                assignment.assignment_id,
                acting=actor,
                previous_credential_id=prior_credential_id,
                credential_id=issued.credential_id,
            )
            prior["revoked_at"] = _timestamp(now)
            prior["revocation_reason"] = "response_recovery"
            accepted = {
                **accepted,
                "credential_id": issued.credential_id,
                "expires_at": _timestamp(issued.expires_at),
                "recovery_count": int(accepted.get("recovery_count", 0)) + 1,
                "recovered_at": _timestamp(now),
                "replaced_credential_id": prior_credential_id,
            }
        elif rebinding:
            assert accepted is not None and prior is not None and prior_credential_id is not None
            if hmac.compare_digest(
                hashlib.sha256(issued.token.encode()).hexdigest(),
                str(prior.get("token_hash", "")),
            ):
                raise ApprovalError(
                    "invalid_assignment_credential",
                    "session rebind must rotate the opaque token material",
                )
            scoped = self._approval.rebind_assignment_credential(
                submission_id,
                assignment.assignment_id,
                acting=actor,
                previous_credential_id=prior_credential_id,
                credential_id=issued.credential_id,
            )
            prior["revoked_at"] = _timestamp(now)
            prior["revocation_reason"] = "session_rebound"
            for prior_request_id, token in tuple(self._volatile_assignment_tokens.items()):
                if hmac.compare_digest(
                    hashlib.sha256(token.encode()).hexdigest(),
                    str(prior.get("token_hash", "")),
                ):
                    self._volatile_assignment_tokens.pop(prior_request_id, None)
            accepted = {
                **accepted,
                "session_id": actor.session_id,
                "credential_id": issued.credential_id,
                "parent_credential_id": actor.credential_id,
                "expires_at": _timestamp(issued.expires_at),
                "accept_request_id": _required_string(request, "request_id"),
                "recovery_count": 0,
                "rebind_count": int(accepted.get("rebind_count", 0)) + 1,
                "rebound_at": _timestamp(now),
                "replaced_credential_id": prior_credential_id,
                "revoked_at": None,
            }
        else:
            scoped = self._approval.bind_assignment_credential(
                submission_id,
                assignment.assignment_id,
                acting=actor,
                credential_id=issued.credential_id,
            )
            accepted = {
                "assignment_id": scoped.assignment_id,
                "submission_id": submission_id,
                "agent_principal_id": actor.principal_id,
                "delegation_root_id": actor.delegation_root_id,
                "delegation_lineage": list(actor.delegation_lineage),
                "device_id": actor.device_id,
                "runtime": actor.runtime,
                "model": actor.model,
                "model_family": actor.model_family,
                "vendor": actor.vendor,
                "session_id": actor.session_id,
                "credential_id": issued.credential_id,
                "parent_credential_id": actor.credential_id,
                "role": scoped.role.value,
                "head_sha": scoped.head_sha,
                "accepted_at": _timestamp(now),
                "accept_request_id": _required_string(request, "request_id"),
                "expires_at": _timestamp(issued.expires_at),
                "recovery_count": 0,
                "rebind_count": 0,
                "revoked_at": None,
            }
        self._accepted_assignments[scoped.assignment_id] = accepted
        self._assignment_credentials[issued.credential_id] = {
            "submission_id": submission_id,
            "assignment_id": scoped.assignment_id,
            "token_hash": hashlib.sha256(issued.token.encode()).hexdigest(),
            "issued_at": _timestamp(now),
            "expires_at": _timestamp(issued.expires_at),
            "revoked_at": None,
            "agent_principal_id": actor.principal_id,
            "delegation_root_id": actor.delegation_root_id,
            "delegation_lineage": list(actor.delegation_lineage),
            "device_id": actor.device_id,
            "runtime": actor.runtime,
            "model": actor.model,
            "model_family": actor.model_family,
            "vendor": actor.vendor,
            "session_id": actor.session_id,
            "parent_credential_id": actor.credential_id,
            "role": scoped.role.value,
            "head_sha": scoped.head_sha,
        }
        self._audit(
            (
                "assignment.credential_recovered"
                if recovering
                else "assignment.session_rebound"
                if rebinding
                else "assignment.accepted"
            ),
            now,
            submission.repository_id,
            self._actor_claims(request),
            {
                "submission_id": submission_id,
                "assignment_id": scoped.assignment_id,
                "assignment_credential_id": issued.credential_id,
                "replaced_credential_id": prior_credential_id,
                "expires_at": _timestamp(issued.expires_at),
            },
        )
        return {
            "assignment": _jsonable(scoped),
            "input_bundle": _jsonable(
                self._approval.assignment_input_bundle(scoped.submission_id, scoped.assignment_id)
            ),
            "credential": issued.token,
            "credential_id": issued.credential_id,
            "expires_at": _timestamp(issued.expires_at),
            "acceptance": copy.deepcopy(accepted),
            "work": work,
        }

    def approval_status(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        with self._lock:
            try:
                self._validate_request_fields("approval_status", request)
                self._trusted_actor(request)
                submission_id = _required_string(request, "submission_id")
                submission = self._approval.submission(submission_id)
                policy_current = True
                try:
                    self._validate_policy_for_submission(request, submission)
                except ApprovalError as exc:
                    if exc.code != "policy_binding_mismatch":
                        raise
                    self._current_delivery_policy(request)
                    self._block_submission_deliveries(submission_id)
                    policy_current = False
                self._reconcile_expired_assignments(
                    submission_id,
                    submission,
                    actor_claims=self._actor_claims(request),
                    now=self._now(),
                )
                self._sync_assignment_obligations(self._now())
                submission = self._approval.submission(submission_id)
                state = self._approval.state(submission_id)
                required_roles = (
                    (Role.CORRECTNESS, Role.SECURITY)
                    if submission.risk_tier is RiskTier.SECURITY_GOVERNANCE
                    else (Role.CORRECTNESS,)
                )
                quorum_states = {
                    SubmissionState.QUORUM_SATISFIED,
                    SubmissionState.INTEGRATION_PENDING,
                    SubmissionState.INTEGRATING,
                    SubmissionState.MERGE_AUTHORIZED,
                    SubmissionState.MERGED,
                    SubmissionState.MONITORING,
                    SubmissionState.ROLLBACK_PENDING,
                    SubmissionState.ROLLBACK_PROPOSING,
                    SubmissionState.REVERTED,
                    SubmissionState.CLOSED,
                }
                assignments = self._approval.assignments(submission_id, current_only=True)
                reviews = self._approval.review_attestations(submission_id, current_only=True)
                context = dict(submission.trusted_context)
                goal_contract = (
                    json.loads(context["goal_contract_json"])
                    if "goal_contract_json" in context
                    else None
                )
                writer_acknowledgement = (
                    json.loads(context["writer_goal_acknowledgement_json"])
                    if "writer_goal_acknowledgement_json" in context
                    else None
                )
                required_ci = (
                    json.loads(context["required_ci_json"])
                    if "required_ci_json" in context
                    else None
                )
                successful_ci = (
                    json.loads(context["successful_ci_json"])
                    if "successful_ci_json" in context
                    else None
                )
                escalation_reasons = sorted(
                    {
                        *json.loads(context.get("escalation_reasons_json", "[]")),
                        *self._approval.human_escalation_reasons(submission_id),
                    }
                )
                return self._response(
                    {
                        "ok": True,
                        "submission_id": submission_id,
                        "state": state.value,
                        "policy_binding_current": policy_current,
                        "blocked_reason": "policy_moved" if not policy_current or self._submission_delivery_blocked(submission_id) else None,
                        "head_sha": submission.head_sha,
                        "base_sha": submission.base_sha,
                        "target_branch": submission.target_branch,
                        "target_sha": self._approval.current_target_sha(submission_id),
                        "policy_version": submission.policy_version,
                        "policy_commit": context.get("policy_commit"),
                        "policy_hash": context.get("policy_hash"),
                        "reviewer_system_policy_version": context.get(
                            "reviewer_system_policy_version"
                        ),
                        "reviewer_system_policy_sha256": context.get(
                            "reviewer_system_policy_sha256"
                        ),
                        "goal_contract": goal_contract,
                        "goal_sha256": context.get("goal_contract_sha256"),
                        "writer_goal_acknowledgement": writer_acknowledgement,
                        "required_ci": required_ci,
                        "required_ci_sha256": context.get("required_ci_sha256"),
                        "successful_ci": successful_ci,
                        "escalation_reasons": escalation_reasons,
                        "assignment_obligations": [
                            item for item in self._assignment_obligations.records(
                                project_id=submission.repository_id
                            ) if item["intent"]["submission_id"] == submission_id
                        ],
                        "risk_tier": submission.risk_tier.value,
                        "review_round": submission.review_round,
                        "verification_evidence_sha256": self._verification_evidence.get(
                            submission_id, {}
                        )
                        .get(str(submission.review_round), {})
                        .get("sha256"),
                        "merge_id": self._recorded_merges.get(submission_id),
                        "merge_candidate": copy.deepcopy(self._merge_candidates.get(submission_id)),
                        "required_review_roles": [role.value for role in required_roles],
                        "quorum_satisfied": policy_current and state in quorum_states and not self._submission_delivery_blocked(submission_id),
                        "reviews": [
                            {
                                "attestation_id": review.attestation_id,
                                "reviewer_principal_id": review.reviewer.principal_id,
                                "role": review.role.value,
                                "head_sha": review.head_sha,
                                "verdict": review.verdict.value,
                                "findings": [
                                    {
                                        "finding_id": finding.finding_id,
                                        "summary": finding.summary,
                                        "blocking": finding.blocking,
                                    }
                                    for finding in review.findings
                                ],
                                "checks": list(review.checks),
                                "evidence": list(review.evidence),
                                "limitations": list(review.limitations),
                                "timestamp": _timestamp(review.timestamp),
                                "expires_at": _timestamp(review.expires_at),
                                "integrity_hash": review.integrity_hash,
                                **(
                                    {
                                        "goal_sha256": review.goal_sha256,
                                        "reviewed_sha": review.reviewed_sha,
                                        "goal_acknowledgement_verdict": (
                                            review.goal_acknowledgement_verdict
                                        ),
                                        "reviewer_vendor": review.reviewer_vendor,
                                        "required_ci_sha256": review.required_ci_sha256,
                                        "policy_commit": review.policy_commit,
                                        "policy_hash": review.policy_hash,
                                        "reviewer_system_policy_version": (
                                            review.reviewer_system_policy_version
                                        ),
                                        "reviewer_system_policy_sha256": (
                                            review.reviewer_system_policy_sha256
                                        ),
                                    }
                                    if review.goal_sha256 is not None
                                    else {}
                                ),
                            }
                            for review in reviews
                        ],
                        "assignments": _jsonable(assignments),
                        "accepted_assignment_ids": sorted(
                            assignment.assignment_id
                            for assignment in assignments
                            if assignment.assignment_id in self._accepted_assignments
                        ),
                    }
                )
            except ApprovalError as exc:
                return self._response(_error(exc.code, str(exc)))

    def acceptance_snapshot(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return audit and terminal status from one locked service snapshot."""

        with self._lock:
            try:
                self._validate_request_fields("acceptance_snapshot", request)
                self._trusted_actor(request)
                project_id = _required_string(request, "project_id")
                submission_id = _required_string(request, "submission_id")
                limit = request.get("limit")
                if (
                    isinstance(limit, bool)
                    or not isinstance(limit, int)
                    or not 1 <= limit <= 999
                ):
                    raise ApprovalError("invalid_request", "snapshot limit must be 1..999")
                common = {
                    key: value
                    for key, value in request.items()
                    if key in _COMMON_REQUEST_FIELDS
                }
                status = self.approval_status(
                    {**common, "project_id": project_id, "submission_id": submission_id}
                )
                if status.get("ok") is not True:
                    return status
                audit = self.audit_query(
                    {**common, "project_id": project_id, "limit": limit}
                )
                if audit.get("ok") is not True:
                    return audit
                canonical_status = copy.deepcopy(dict(status))
                for field in ("protocol_version", "request_id", "server_time"):
                    canonical_status.pop(field, None)
                snapshot = {
                    "schema_version": "1",
                    "project_id": project_id,
                    "submission_id": submission_id,
                    "events": copy.deepcopy(audit.get("events", [])),
                    "approval_status": canonical_status,
                }
                encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
                snapshot["snapshot_sha256"] = "sha256:" + hashlib.sha256(
                    encoded.encode()
                ).hexdigest()
                return self._response(
                    {"ok": True, "acceptance_snapshot": snapshot},
                    request_id=(
                        str(request["request_id"])
                        if isinstance(request.get("request_id"), str)
                        else None
                    ),
                )
            except ApprovalError as exc:
                return self._response(_error(exc.code, str(exc)))

    # -- Capabilities, audit and durable state ---------------------------

    def capabilities(self) -> Mapping[str, Any]:
        core = dict(self._coordination.capabilities())
        operations = set(core.get("operations", ()))
        operations.update(_GOVERNANCE_OPERATIONS)
        operations.update(_EXTENSION_OPERATIONS)
        features = dict(core.get("features", {}))
        with self._lock:
            live_watchers = self._live_watcher_sessions(self._now())
        features.update(
            {
                "autonomous_approval": True,
                "assignment_extensions": True,
                "assignment_delivery": True,
                "scoped_assignment_credentials": self._assignment_credential_issuer is not None,
                "trusted_submission_verification": (
                    self._submission_verification_gateway is not None
                ),
                "git_host_merge_gateway": self._merge_gateway is not None,
                "trusted_monitor_signals": self._monitor_signal_gateway is not None,
                "signed_worker_attestations": self._worker_attestation_verifier is not None,
                "composite_audit": True,
                "exact_sha_binding": True,
                "principal_catalog_binding": True,
                "constitutional_principal_catalog": True,
                "restart_safe_assignment_rebinding": True,
                "session_binding_receipts": True,
                "legacy_session_heartbeat": True,
                "receiver_session_recovery": True,
                "service_policy_evidence": True,
                "durable_delivery_outbox": self._delivery_outbox.available,
                "observation_gated_delivery_ack": True,
                "runtime_wakeup_polling": True,
                "delivery_observation_gateway": self._delivery_outbox.gatewayed,
                "github_delivery_kinds": sorted(self._delivery_outbox.supported_kinds),
                "autonomous_watcher_runtimes": list(self._autonomous_watcher_runtimes),
                "autonomous_watcher_principals": list(self._autonomous_watcher_principals),
                "live_watcher_sessions": live_watchers,
                "watcher_lease_seconds": self._watcher_lease_seconds,
                "live_runtime_watchers": sorted(
                    {item["runtime"] for item in live_watchers}
                ),
            }
        )
        return {
            **core,
            "protocol_version": PROTOCOL_VERSION,
            "backend": "governance_in_memory",
            "operations": sorted(operations),
            "features": features,
        }

    def audit_query(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        core = dict(self._coordination.audit_query(request))
        if not core.get("ok"):
            return core
        project_id = request.get("project_id")
        event_types = request.get("event_types")
        allowed = set(event_types) if isinstance(event_types, list) else None
        governance = [
            copy.deepcopy(event)
            for event in self._governance_audit
            if event["project_id"] == project_id
            and (allowed is None or event["event_type"] in allowed)
        ]
        after = request.get("after_governance_audit_id")
        if isinstance(after, str):
            governance = [event for event in governance if event["audit_id"] > after]
        limit = request.get("limit", 100)
        governance = (
            governance[:limit] if isinstance(limit, int) and not isinstance(limit, bool) else []
        )
        coordination_events = [
            {**event, "audit_source": "coordination"} for event in core.get("events", [])
        ]
        governance_events = [{**event, "audit_source": "governance"} for event in governance]
        core["events"] = sorted(
            [*coordination_events, *governance_events],
            key=lambda event: (event.get("at", ""), event.get("audit_id", "")),
        )[:limit]
        core["governance_events"] = governance_events
        return core

    def export_state(self) -> JsonObject:
        with self._lock:
            state = {
                "state_version": self.STATE_VERSION,
                "protocol_version": PROTOCOL_VERSION,
                "coordination": self._coordination.export_state(),
                "approval": self._approval.export_state(),
                "idempotency": self._idempotency,
                "submission_ids": self._submission_ids,
                "assignment_obligations": self._assignment_obligations.export_state(),
                "accepted_assignments": self._accepted_assignments,
                "assignment_credentials": self._assignment_credentials,
                "verification_evidence": self._verification_evidence,
                "review_worker_verifications": self._review_worker_verifications,
                "recorded_merges": self._recorded_merges,
                "latest_merges": self._latest_merges,
                "merge_candidates": self._merge_candidates,
                "merge_authorizations": self._merge_authorizations,
                "submission_challenges": self._submission_challenges,
                "terminal_goal_escalations": self._terminal_goal_escalations,
                "active_bindings": self._active_bindings,
                "delivery_outbox": self._delivery_outbox.export_state(),
                "watcher_liveness": {
                    "schema_version": "2",
                    "boot_id": self._watcher_boot_id,
                    "polls": self._watcher_polls,
                },
                "governance_audit": self._governance_audit,
                "audit_counter": self._audit_counter,
            }
            return json.loads(json.dumps(state, sort_keys=True))

    @classmethod
    def from_state(
        cls,
        state: Mapping[str, Any],
        *,
        selection_secret: bytes,
        principal_catalog: Mapping[str, AgentIdentity | ConstitutionalIdentity],
        coordination_clock: Clock | None = None,
        approval_clock: Clock | None = None,
        nonce_source: NonceSource | None = None,
        assignment_credential_issuer: AssignmentCredentialIssuer | None = None,
        submission_verification_gateway: SubmissionVerificationGateway | None = None,
        merge_gateway: Phase4MergeGateway | None = None,
        monitor_signal_gateway: MonitorSignalGateway | None = None,
        worker_attestation_verifier: WorkerAttestationVerifier | None = None,
        active_binding_signing_key: bytes | None = None,
        active_binding_signing_key_id: str | None = None,
        active_binding_ttl_seconds: int = 24 * 60 * 60,
        delivery_gateway: DeliveryGateway | None = None,
        delivery_signing_key: bytes | None = None,
        delivery_signing_key_id: str | None = None,
        delivery_ttl_seconds: int = 24 * 60 * 60,
        delivery_max_failures: int = 5,
        delivery_retry_base_seconds: int = 5,
        autonomous_watcher_runtimes: Sequence[str] = ("claude", "codex"),
        autonomous_watcher_principals: Sequence[str] | None = None,
        watcher_credential_revoked: Callable[[str], bool] | None = None,
        watcher_credential_current: Callable[[Mapping[str, Any]], bool] | None = None,
        watcher_lease_seconds: int = 900,
        watcher_boot_id: str | None = None,
    ) -> "GovernanceCoordinationBackend":
        if state.get("state_version") not in {"1", cls.STATE_VERSION}:
            raise ValueError("unsupported governance backend state version")
        if state.get("state_version") == "1" and "assignment_obligations" in state:
            raise ValueError("assignment obligation state cannot be downgraded")
        if state.get("protocol_version") != PROTOCOL_VERSION:
            raise ValueError("governance protocol version mismatch")
        coordination = InMemoryCoordinationBackend.from_state(
            state["coordination"], clock=coordination_clock
        )
        approval_kwargs: dict[str, Any] = {
            "selection_secret": selection_secret,
            "clock": approval_clock or coordination_clock or _utc_now,
        }
        if nonce_source is not None:
            approval_kwargs["nonce_source"] = nonce_source
        approval = ApprovalEngine.from_state(state["approval"], **approval_kwargs)
        backend = cls(
            coordination,
            approval,
            principal_catalog=principal_catalog,
            clock=approval_clock or coordination_clock,
            assignment_credential_issuer=assignment_credential_issuer,
            submission_verification_gateway=submission_verification_gateway,
            merge_gateway=merge_gateway,
            monitor_signal_gateway=monitor_signal_gateway,
            worker_attestation_verifier=worker_attestation_verifier,
            active_binding_signing_key=active_binding_signing_key,
            active_binding_signing_key_id=active_binding_signing_key_id,
            active_binding_ttl_seconds=active_binding_ttl_seconds,
            delivery_gateway=delivery_gateway,
            delivery_signing_key=delivery_signing_key,
            delivery_signing_key_id=delivery_signing_key_id,
            delivery_ttl_seconds=delivery_ttl_seconds,
            delivery_max_failures=delivery_max_failures,
            delivery_retry_base_seconds=delivery_retry_base_seconds,
            autonomous_watcher_runtimes=autonomous_watcher_runtimes,
            autonomous_watcher_principals=autonomous_watcher_principals,
            watcher_credential_revoked=watcher_credential_revoked,
            watcher_credential_current=watcher_credential_current,
            watcher_lease_seconds=watcher_lease_seconds,
            watcher_boot_id=watcher_boot_id,
        )
        with backend._lock:
            liveness = state.get("watcher_liveness")
            if liveness is not None:
                if not isinstance(liveness, Mapping):
                    raise ApprovalError("invalid_state", "watcher liveness state is malformed")
                if (
                    liveness.get("boot_id") == backend._watcher_boot_id
                    and liveness.get("schema_version") == "2"
                ):
                    polls = liveness.get("polls")
                    if not isinstance(polls, Mapping):
                        raise ApprovalError("invalid_state", "watcher poll state is malformed")
                    for session_id, proof in polls.items():
                        if (
                            not isinstance(session_id, str)
                            or not session_id
                            or not isinstance(proof, Mapping)
                            or not isinstance(proof.get("seen_at"), str)
                            or not isinstance(proof.get("request"), Mapping)
                        ):
                            raise ApprovalError("invalid_state", "watcher poll state is malformed")
                        try:
                            timestamp = proof["seen_at"]
                            seen = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                            if seen.tzinfo is None or seen.utcoffset() is None:
                                raise ValueError("timezone required")
                            seen = seen.astimezone(timezone.utc)
                        except (ValueError, OverflowError) as exc:
                            raise ApprovalError(
                                "invalid_state", "watcher poll timestamp is malformed"
                            ) from exc
                        backend._watcher_polls[session_id] = {
                            "seen_at": _timestamp(seen),
                            "request": copy.deepcopy(dict(proof["request"])),
                        }
            backend._idempotency = copy.deepcopy(dict(state["idempotency"]))
            backend._submission_ids = [str(item) for item in state["submission_ids"]]
            if state["state_version"] == cls.STATE_VERSION:
                try:
                    backend._assignment_obligations = AssignmentObligations.from_state(
                        state.get("assignment_obligations")
                    )
                except AssignmentDeliveryError as exc:
                    raise ApprovalError("invalid_state", str(exc)) from exc
            backend._accepted_assignments = copy.deepcopy(dict(state["accepted_assignments"]))
            backend._assignment_credentials = copy.deepcopy(dict(state["assignment_credentials"]))
            backend._verification_evidence = copy.deepcopy(dict(state["verification_evidence"]))
            backend._review_worker_verifications = copy.deepcopy(
                dict(state.get("review_worker_verifications", {}))
            )
            backend._recorded_merges = {
                str(key): str(value) for key, value in dict(state["recorded_merges"]).items()
            }
            backend._latest_merges = {
                str(key): str(value) for key, value in dict(state.get("latest_merges", {})).items()
            }
            if not backend._latest_merges:
                backend._rebuild_latest_merges()
            elif backend._latest_merges != backend._computed_latest_merges():
                raise ApprovalError("invalid_state", "latest governed merge index is inconsistent")
            backend._merge_candidates = copy.deepcopy(dict(state.get("merge_candidates", {})))
            backend._merge_authorizations = copy.deepcopy(dict(state["merge_authorizations"]))
            backend._submission_challenges = copy.deepcopy(
                dict(state.get("submission_challenges", {}))
            )
            backend._terminal_goal_escalations = copy.deepcopy(
                dict(state.get("terminal_goal_escalations", {}))
            )
            backend._active_bindings = copy.deepcopy(dict(state.get("active_bindings", {})))
            delivery_state = state.get("delivery_outbox")
            if delivery_state is not None:
                if not isinstance(delivery_state, Mapping):
                    raise ApprovalError("invalid_state", "delivery outbox state is malformed")
                try:
                    backend._delivery_outbox.restore_state(delivery_state)
                except DeliveryError as exc:
                    raise ApprovalError("invalid_state", str(exc)) from exc
            backend._governance_audit = copy.deepcopy(list(state["governance_audit"]))
            backend._audit_counter = int(state["audit_counter"])
            backend._validate_restored_assignment_bindings()
            linked_ids = {
                delivery_id for record in backend._assignment_obligations.export_state()["records"].values()
                for delivery_id in record["delivery_ids"]
            }
            for delivery_id, delivery in backend._delivery_outbox.export_state()["records"].items():
                if backend._reserved_assignment_reference(delivery) and delivery_id not in linked_ids:
                    if state["state_version"] == "1":
                        backend._delivery_outbox.quarantine(
                            delivery_id, now=backend._now(), reason="unlinked_legacy_assignment_reference",
                        )
                    elif delivery["state"] not in {"acknowledged", "dead_letter"}:
                        raise ApprovalError("invalid_state", "live service reference has no obligation binding")
            backend._validate_restored_assignment_obligations()
            backend._validate_restored_active_bindings()
        return backend

    def _validate_restored_assignment_obligations(self) -> None:
        for submission_id in self._submission_ids:
            submission = self._approval.submission(submission_id)
            assignments = {item.assignment_id: item for item in self._approval.assignments(submission_id)}
            for record in self._assignment_obligations.records(project_id=submission.repository_id):
                intent = record["intent"]
                if intent["submission_id"] != submission_id:
                    continue
                assignment = assignments.get(intent["assignment_id"])
                if assignment is None:
                    raise ApprovalError("invalid_state", "obligation assignment has no authority")
                expected = {
                    "agent_principal_id": assignment.identity.principal_id,
                    "runtime": assignment.identity.runtime, "role": assignment.role.value,
                    "purpose": assignment.purpose.value,
                    "input_bundle_sha256": assignment.input_bundle_hash,
                    "goal_digest": dict(submission.trusted_context).get("goal_contract_sha256", "").removeprefix("sha256:"),
                }
                expires = assignment.expires_at
                if intent["operation"] == "record_merge":
                    authorization = self._merge_authorizations.get(intent["authorization_id"])
                    if (not isinstance(authorization, Mapping)
                            or authorization.get("assignment_id") != assignment.assignment_id
                            or authorization.get("submission_id") != submission_id):
                        raise ApprovalError("invalid_state", "obligation merge authorization differs")
                    expires = min(expires, _parse_timestamp(authorization["expires_at"]))
                expected["expires_at"] = _timestamp(expires)
                if any(intent[field] != value for field, value in expected.items()):
                    raise ApprovalError("invalid_state", "obligation differs from assignment authority")
                for delivery_id in record["delivery_ids"]:
                    delivery = self._delivery_outbox.inspect(delivery_id)
                    if delivery is None:
                        # Compacted transport history does not erase the durable
                        # obligation. Polling can create another bounded attempt.
                        continue
                    if (delivery["payload"] != assignment_delivery_payload(intent)
                            or delivery["project_id"] != intent["project_id"]
                            or delivery["delivery_kind"] != "runtime_wakeup"
                            or delivery["receiver"]["runtime_principal"] != intent["agent_principal_id"]
                            or delivery["receiver"]["runtime"] != intent["runtime"]
                            or (record["status"] == "pending" and delivery["state"] == "acknowledged")):
                        raise ApprovalError("invalid_state", "obligation delivery binding differs")
        known = set(self._submission_ids)
        if set(self._assignment_obligations.export_state()["blocked_submissions"]) - known:
            raise ApprovalError("invalid_state", "blocked submission has no authority")
        if any(record["intent"]["submission_id"] not in known
               or self._approval.submission(record["intent"]["submission_id"]).repository_id != record["intent"]["project_id"]
               for record in self._assignment_obligations.export_state()["records"].values()):
            raise ApprovalError("invalid_state", "obligation submission has no authority")

    @staticmethod
    def _latest_merge_key(project_id: str, target_branch: str) -> str:
        return f"{project_id}\0{target_branch}"

    def _computed_latest_merges(self) -> dict[str, str]:
        latest: dict[str, tuple[datetime, int, str]] = {}
        for submission_id, recorded_merge_id in self._recorded_merges.items():
            submission = self._approval.submission(submission_id)
            merge = self._approval.merge_record(submission_id)
            if merge is None or merge.merge_id != recorded_merge_id:
                raise ApprovalError(
                    "invalid_state", "recorded merge index differs from approval authority"
                )
            key = self._latest_merge_key(submission.repository_id, submission.target_branch)
            _, separator, raw_sequence = merge.merge_id.rpartition("-")
            sequence = int(raw_sequence) if separator and raw_sequence.isdigit() else -1
            candidate = (merge.merged_at, sequence, merge.merge_id)
            if key not in latest or candidate > latest[key]:
                latest[key] = candidate
        return {key: merge_id for key, (_, _, merge_id) in latest.items()}

    def _rebuild_latest_merges(self) -> None:
        """Migrate state-v1 snapshots created before the explicit branch index."""

        self._latest_merges = self._computed_latest_merges()

    def _validate_restored_assignment_bindings(self) -> None:
        """Migrate additive provenance fields and reject split authority state."""

        assignments: dict[str, Assignment] = {}
        for submission_id in self._submission_ids:
            for assignment in self._approval.assignments(submission_id):
                if assignment.assignment_id in assignments:
                    raise ApprovalError("invalid_state", "assignment ID is not globally unique")
                assignments[assignment.assignment_id] = assignment

        stable_fields = (
            "agent_principal_id",
            "delegation_root_id",
            "delegation_lineage",
            "device_id",
            "runtime",
            "model",
            "model_family",
            "vendor",
        )
        for assignment_id, raw_accepted in self._accepted_assignments.items():
            if not isinstance(raw_accepted, dict):
                raise ApprovalError("invalid_state", "accepted assignment record is malformed")
            try:
                assignment = assignments[assignment_id]
            except KeyError as exc:
                raise ApprovalError(
                    "invalid_state", "accepted assignment has no approval authority"
                ) from exc
            identity = assignment.identity
            expected_stable: JsonObject = {
                "agent_principal_id": identity.principal_id,
                "delegation_root_id": identity.delegation_root_id,
                "delegation_lineage": list(identity.delegation_lineage),
                "device_id": identity.device_id,
                "runtime": identity.runtime,
                "model": identity.model,
                "model_family": identity.model_family,
                "vendor": identity.vendor,
            }
            for field, value in expected_stable.items():
                raw_accepted.setdefault(field, value)
            raw_accepted.setdefault("rebind_count", 0)
            expected_binding = {
                **expected_stable,
                "assignment_id": assignment.assignment_id,
                "submission_id": assignment.submission_id,
                "session_id": identity.session_id,
                "credential_id": identity.credential_id,
                "role": assignment.role.value,
                "head_sha": assignment.head_sha,
            }
            if any(raw_accepted.get(field) != value for field, value in expected_binding.items()):
                raise ApprovalError(
                    "invalid_state", "accepted assignment differs from approval authority"
                )
            credential = self._assignment_credentials.get(identity.credential_id)
            if not isinstance(credential, dict):
                raise ApprovalError(
                    "invalid_state", "accepted assignment credential record is missing"
                )
            credential_expected = {
                **expected_stable,
                "assignment_id": assignment.assignment_id,
                "submission_id": assignment.submission_id,
                "session_id": identity.session_id,
                "parent_credential_id": raw_accepted.get("parent_credential_id"),
                "role": assignment.role.value,
                "head_sha": assignment.head_sha,
            }
            for field in stable_fields:
                credential.setdefault(field, credential_expected[field])
            if any(credential.get(field) != value for field, value in credential_expected.items()):
                raise ApprovalError(
                    "invalid_state", "assignment credential differs from approval authority"
                )
            accepted_revoked = raw_accepted.get("revoked_at") is not None
            credential_revoked = credential.get("revoked_at") is not None
            if accepted_revoked and not credential_revoked:
                raise ApprovalError(
                    "invalid_state", "accepted assignment revocation state is inconsistent"
                )

        for credential_id, raw_credential in self._assignment_credentials.items():
            if not isinstance(raw_credential, dict):
                raise ApprovalError("invalid_state", "assignment credential record is malformed")
            assignment_id = raw_credential.get("assignment_id")
            assignment = assignments.get(str(assignment_id))
            if assignment is None:
                raise ApprovalError(
                    "invalid_state", "assignment credential has no approval authority"
                )
            identity = assignment.identity
            historical_stable = {
                "agent_principal_id": identity.principal_id,
                "delegation_root_id": identity.delegation_root_id,
                "delegation_lineage": list(identity.delegation_lineage),
                "device_id": identity.device_id,
                "runtime": identity.runtime,
                "model_family": identity.model_family,
                "vendor": identity.vendor,
            }
            for field, value in historical_stable.items():
                raw_credential.setdefault(field, value)
            if any(
                raw_credential.get(field) != value for field, value in historical_stable.items()
            ):
                raise ApprovalError(
                    "invalid_state", "assignment credential changed constitutional provenance"
                )
            if raw_credential.get("revoked_at") is None:
                accepted = self._accepted_assignments.get(str(assignment_id))
                if (
                    not isinstance(accepted, Mapping)
                    or accepted.get("credential_id") != credential_id
                ):
                    raise ApprovalError(
                        "invalid_state", "live assignment credential is not the accepted binding"
                    )

    def _validate_restored_active_bindings(self) -> None:
        """Reject forged, drifted, or multiply-active host binding receipts."""

        active_subjects: set[tuple[str, str]] = set()
        for binding_id, record in self._active_bindings.items():
            if not isinstance(record, Mapping) or record.get("binding_id") != binding_id:
                raise ApprovalError("invalid_state", "active binding record is malformed")
            binding = record.get("binding")
            if (
                not isinstance(binding, Mapping)
                or set(binding) != ACTIVE_BINDING_BASE_FIELDS
                or binding.get("schema_version") != ACTIVE_BINDING_SCHEMA_VERSION
            ):
                raise ApprovalError("invalid_state", "active binding base is malformed")
            try:
                digest = active_binding_sha256(binding)
                registered_at = _parse_timestamp(str(record.get("registered_at", "")))
                expires_at = _parse_timestamp(str(record.get("expires_at", "")))
            except (TypeError, ValueError) as exc:
                raise ApprovalError("invalid_state", "active binding receipt is malformed") from exc
            if (
                record.get("binding_sha256") != digest
                or expires_at <= registered_at
                or record.get("status") not in {"active", "revoked"}
                or not self._active_binding_signature_is_valid(record)
            ):
                raise ApprovalError("invalid_state", "active binding receipt integrity is invalid")
            if record.get("status") == "revoked":
                if not record.get("revoked_at") or not record.get("revocation_reason"):
                    raise ApprovalError("invalid_state", "active binding revocation is incomplete")
                continue
            if record.get("revoked_at") is not None:
                raise ApprovalError("invalid_state", "active binding status contradicts revocation")
            subject = (str(binding["project_id"]), str(binding["repository_root"]))
            if subject in active_subjects:
                raise ApprovalError(
                    "invalid_state", "multiple active bindings exist for one host repository"
                )
            active_subjects.add(subject)

    # -- Trusted-boundary and mapping helpers ----------------------------

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ApprovalError("invalid_clock", "governance clock must be timezone-aware")
        return value.astimezone(timezone.utc)

    def _mutate(
        self,
        operation: str,
        request: Mapping[str, Any],
        function: Callable[[Mapping[str, Any], AgentIdentity, datetime], JsonObject],
    ) -> Mapping[str, Any]:
        with self._lock:
            now = self._now()
            if not self._coordination.capabilities().get("available"):
                return self._response(
                    _error(
                        "service_unavailable",
                        "coordination authority is unavailable; governance authority is denied",
                    ),
                    now,
                )
            try:
                self._validate_request_fields(operation, request)
                request_id = _required_string(request, "request_id")
                canonical_request = json.dumps(dict(request), sort_keys=True, separators=(",", ":"))
                fingerprint = hashlib.sha256(canonical_request.encode()).hexdigest()
            except ApprovalError as exc:
                return self._response(_error(exc.code, str(exc)), now)
            except (TypeError, ValueError):
                return self._response(
                    _error("invalid_request", "request must be JSON serializable"), now
                )
            previous = self._idempotency.get(request_id)
            actor: AgentIdentity | None = None
            if previous is not None:
                if previous["operation"] != operation or previous["fingerprint"] != fingerprint:
                    return self._response(
                        _error(
                            "idempotency_conflict",
                            "request_id was already used for another operation or payload",
                            request_id=request_id,
                        ),
                        now,
                    )
                # Idempotency preserves the operation result, not authority.
                # A stopped/revoked session must not replay a prior success.
                try:
                    actor = self._trusted_actor(request)
                except ApprovalError as exc:
                    return self._response(_error(exc.code, str(exc)), now, request_id=request_id)
                replay = copy.deepcopy(previous["response"])
                if operation == "assignment_accept" and replay.get("ok") is True:
                    # The cached response is not a grant of present authority.
                    # Decisions can have sealed since acceptance, or a session
                    # can now be bound to a different assignment credential.
                    try:
                        assignment, work = self._acceptance_work(request, actor)
                        binding = self._accepted_assignments.get(assignment.assignment_id, {})
                        if (
                            binding.get("session_id") != actor.session_id
                            or binding.get("parent_credential_id") != actor.credential_id
                            or binding.get("credential_id") != replay.get("credential_id")
                            or binding.get("credential_id") != assignment.identity.credential_id
                            or binding.get("revoked_at") is not None
                        ):
                            raise ApprovalError(
                                "credential_binding_conflict", "acceptance binding changed"
                            )
                        scoped = self._assignment_credentials.get(assignment.identity.credential_id)
                        if not isinstance(scoped, Mapping) or scoped.get("revoked_at") is not None:
                            raise ApprovalError("credential_revoked", "assignment credential revoked")
                    except ApprovalError as exc:
                        return self._response(_error(exc.code, str(exc)), now, request_id=request_id)
                    token = self._volatile_assignment_tokens.get(request_id)
                    if token is not None and now < _parse_timestamp(str(scoped["expires_at"])):
                        replay["credential"] = token
                        replay["credential_replay_available"] = True
                        replay["assignment"] = _jsonable(assignment)
                        replay["work"] = work
                        return replay
                    # A successful acceptance committed before its one-time
                    # token response was lost (for example across restart).
                    # Re-enter the exact operation so _assignment_accept can
                    # perform its single bounded replacement.
                else:
                    return replay
            try:
                if actor is None:
                    actor = self._trusted_actor(request)
                result = {"ok": True, **function(request, actor, now)}
            except ApprovalError as exc:
                result = _error(exc.code, str(exc))
            if actor is not None:
                # A rejected mutation can still seal or supersede work. Persist
                # its successor/disposition before a transport ACK can succeed.
                self._sync_assignment_obligations(now)
            response = self._response(result, now, request_id=request_id)
            stored_response = copy.deepcopy(response)
            if operation == "assignment_accept" and response.get("ok") is True:
                token = response.get("credential")
                if isinstance(token, str):
                    self._volatile_assignment_tokens[request_id] = token
                stored_response.pop("credential", None)
                stored_response["credential_replay_available"] = False
            error_code = response.get("error", {}).get("code")
            retriable_error = response.get("ok") is False and (
                error_code in _RETRIABLE_GOVERNANCE_ERRORS
                or (operation == "record_merge" and error_code in _RETRIABLE_RECORD_MERGE_ERRORS)
            )
            if not retriable_error:
                self._idempotency[request_id] = {
                    "operation": operation,
                    "fingerprint": fingerprint,
                    "response": stored_response,
                }
            return response

    def _response(
        self,
        response: Mapping[str, Any],
        now: datetime | None = None,
        *,
        request_id: str | None = None,
    ) -> JsonObject:
        result = dict(_jsonable(response))
        result.setdefault("server_time", _timestamp(now or self._now()))
        if request_id is not None:
            result.setdefault("request_id", request_id)
        return result

    def _actor_claims(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        claims = request.get("_authenticated_actor")
        if not isinstance(claims, Mapping):
            raise ApprovalError(
                "trusted_actor_required", "service-injected _authenticated_actor is required"
            )
        return claims

    @staticmethod
    def _validate_request_fields(operation: str, request: Mapping[str, Any]) -> None:
        allowed = _COMMON_REQUEST_FIELDS | _REQUEST_FIELDS[operation]
        unknown = sorted(str(field) for field in request if field not in allowed)
        if unknown:
            raise ApprovalError(
                "unknown_request_field",
                f"{operation} does not accept field(s): {', '.join(unknown)}",
            )

    def _trusted_actor(self, request: Mapping[str, Any]) -> AgentIdentity:
        actor, _ = self._trusted_actor_session(request)
        return actor

    def _trusted_actor_session(
        self, request: Mapping[str, Any],
    ) -> tuple[AgentIdentity, Mapping[str, Any]]:
        forbidden = _find_forbidden_identity_key(request)
        if forbidden:
            raise ApprovalError(
                "untrusted_identity_field",
                f"identity field {forbidden} is not accepted from the client payload",
            )
        claims = self._actor_claims(request)
        required = (
            "agent_principal_id",
            "delegation_root_id",
            "session_id",
            "credential_id",
            "human_principal_id",
        )
        values: dict[str, str] = {}
        for field in required:
            value = claims.get(field)
            if not isinstance(value, str) or not value:
                raise ApprovalError("invalid_authenticated_actor", f"actor {field} is invalid")
            values[field] = value
            top_level = request.get(field)
            if top_level is not None and top_level != value:
                raise ApprovalError(
                    "credential_scope_mismatch", f"{field} differs from authenticated actor"
                )
        roles = claims.get("roles")
        if (
            not isinstance(roles, list)
            or not roles
            or not all(isinstance(role, str) and role in _CANONICAL_ROLES for role in roles)
        ):
            raise ApprovalError("invalid_authenticated_actor", "actor roles are not canonical")
        try:
            constitutional = self._principal_catalog[values["agent_principal_id"]]
        except KeyError as exc:
            raise ApprovalError(
                "unknown_principal", "authenticated principal is not in the trusted catalogue"
            ) from exc
        if values["delegation_root_id"] != constitutional.delegation_root_id:
            raise ApprovalError(
                "principal_catalog_mismatch",
                "authenticated delegation_root_id does not match the trusted principal catalogue",
            )
        project_id = _required_string(request, "project_id")
        context = self._coordination.authorization_context(
            constitutional.principal_id, values["session_id"],
        )
        registered = context["identity"]
        if not isinstance(registered, Mapping):
            raise ApprovalError("identity_not_registered", "principal is not registered")
        registration_checks = {
            "delegation_root_id": constitutional.delegation_root_id,
            "device_id": constitutional.device_id,
            "human_principal_id": values["human_principal_id"],
        }
        if any(registered.get(field) != value for field, value in registration_checks.items()):
            raise ApprovalError(
                "identity_registration_mismatch",
                "trusted principal differs from coordination registration",
            )
        if project_id not in registered.get("project_ids", ()):
            raise ApprovalError(
                "repository_access_denied", "principal is not registered for project"
            )
        registered_roles = set(registered.get("roles", ()))
        if registered_roles != set(constitutional.roles):
            raise ApprovalError(
                "identity_registration_mismatch",
                "coordination roles differ from the constitutional principal catalogue",
            )
        if not set(roles) <= registered_roles:
            raise ApprovalError("role_denied", "credential role exceeds registered authority")
        session = context["session"]
        if not isinstance(session, Mapping):
            raise ApprovalError("session_not_found", "authenticated session is not registered")
        polling_credential_id = session.get("credential_id")
        if not isinstance(polling_credential_id, str) or not polling_credential_id:
            raise ApprovalError("session_identity_mismatch", "session credential is malformed")
        if polling_credential_id != registered.get("credential_id"):
            raise ApprovalError(
                "session_identity_mismatch",
                "session credential differs from the current principal registration",
            )
        if context["session_credential_revoked"]:
            raise ApprovalError("credential_revoked", "credential has been revoked")
        session_checks = {
            "agent_principal_id": constitutional.principal_id,
            "credential_id": polling_credential_id,
            "delegation_root_id": constitutional.delegation_root_id,
            "device_id": constitutional.device_id,
            "human_principal_id": values["human_principal_id"],
            "project_id": project_id,
        }
        if any(session.get(field) != value for field, value in session_checks.items()):
            raise ApprovalError(
                "session_identity_mismatch", "session differs from trusted principal binding"
            )
        if session.get("status") != "active":
            raise ApprovalError("session_inactive", "session is not active")
        if self._now() >= _parse_timestamp(str(session["expires_at"])):
            raise ApprovalError("session_expired", "session heartbeat lease has expired")
        if not set(roles) <= set(session.get("roles", ())):
            raise ApprovalError("role_denied", "credential role exceeds live session authority")
        if (
            session.get("runtime") != constitutional.runtime
            or session.get("model") != constitutional.model
        ):
            raise ApprovalError(
                "session_identity_mismatch", "runtime/model provenance differs from catalogue"
            )
        presented_credential_id = values["credential_id"]
        scoped_credential = presented_credential_id != polling_credential_id
        scoped_record: Mapping[str, Any] | None = None
        if scoped_credential:
            scoped_record = self._assignment_credentials.get(presented_credential_id)
            if not isinstance(scoped_record, Mapping):
                raise ApprovalError(
                    "principal_catalog_mismatch",
                    "credential is neither the live polling credential nor an accepted assignment credential",
                )
            if scoped_record.get("revoked_at") is not None:
                raise ApprovalError("credential_revoked", "assignment credential has been revoked")
            scoped_checks = {
                "agent_principal_id": constitutional.principal_id,
                "delegation_root_id": constitutional.delegation_root_id,
                "session_id": values["session_id"],
                "parent_credential_id": polling_credential_id,
            }
            optional_constitutional_checks = {
                "device_id": constitutional.device_id,
                "runtime": constitutional.runtime,
                "model": constitutional.model,
                "model_family": constitutional.model_family,
                "vendor": constitutional.vendor,
            }
            if any(
                scoped_record.get(field) != value for field, value in scoped_checks.items()
            ) or any(
                field in scoped_record and scoped_record.get(field) != value
                for field, value in optional_constitutional_checks.items()
            ):
                raise ApprovalError(
                    "assignment_credential_mismatch",
                    "assignment credential provenance does not match the live constitutional principal",
                )
            if self._now() >= _parse_timestamp(str(scoped_record["expires_at"])):
                raise ApprovalError("credential_expired", "assignment credential has expired")
            scope_fields = (
                (
                    "submission_id",
                    "credential_submission_id",
                    scoped_record["submission_id"],
                ),
                (
                    "assignment_id",
                    "credential_assignment_id",
                    scoped_record["assignment_id"],
                ),
            )
            for actor_field, request_field, expected_value in scope_fields:
                if (
                    claims.get(actor_field) != expected_value
                    or request.get(request_field) != expected_value
                ):
                    raise ApprovalError(
                        "assignment_scope_mismatch",
                        f"{request_field} does not match the accepted assignment credential",
                    )
            if set(roles) != {scoped_record["role"]}:
                raise ApprovalError(
                    "assignment_scope_mismatch",
                    "assignment credential role is not narrowly scoped",
                )
        elif any(field in claims for field in ("submission_id", "assignment_id")) or any(
            field in request for field in ("credential_submission_id", "credential_assignment_id")
        ):
            raise ApprovalError(
                "assignment_scope_mismatch",
                "polling credential cannot carry assignment scope",
            )
        live_identity = constitutional.bind(
            session_id=values["session_id"],
            credential_id=presented_credential_id,
        )
        return live_identity, session

    @staticmethod
    def _require_actor_role(claims: Mapping[str, Any], allowed: set[str]) -> None:
        roles = claims.get("roles")
        if not isinstance(roles, list) or not set(roles) & allowed:
            raise ApprovalError("role_denied", "authenticated actor lacks the required role")

    def _validate_policy_evidence(
        self,
        request: Mapping[str, Any],
        *,
        project_id: str,
        target_branch: str,
        policy_version: str,
    ) -> Mapping[str, Any]:
        evidence = request.get("_service_policy_evidence")
        if not isinstance(evidence, Mapping):
            raise ApprovalError(
                "service_policy_evidence_required",
                "service-injected policy evidence is required",
            )
        required_strings = (
            "organization_id",
            "project_id",
            "canonical_remote",
            "git_host_repository_id",
            "service_identity",
            "target_branch",
            "policy_version",
            "policy_commit",
            "policy_hash",
        )
        for field in required_strings:
            if not isinstance(evidence.get(field), str) or not evidence[field]:
                raise ApprovalError(
                    "invalid_policy_evidence", f"policy evidence {field} is invalid"
                )
        for field in ("active", "protected_branch_verified", "registration_matches"):
            if evidence.get(field) is not True:
                raise ApprovalError("policy_inactive", f"policy evidence {field} is not true")
        if evidence["project_id"] != project_id:
            raise ApprovalError("policy_binding_mismatch", "policy project does not match request")
        if evidence["organization_id"] != request.get("organization_id"):
            raise ApprovalError(
                "policy_binding_mismatch", "policy organization does not match request"
            )
        if evidence["target_branch"] != target_branch:
            raise ApprovalError("policy_binding_mismatch", "policy target branch does not match")
        if evidence["policy_version"] != policy_version:
            raise ApprovalError("policy_binding_mismatch", "policy version does not match")
        if not _SHA_RE.fullmatch(str(evidence["policy_commit"]).lower()):
            raise ApprovalError("invalid_policy_evidence", "policy_commit must be a full SHA")
        if not _HASH_RE.fullmatch(str(evidence["policy_hash"]).lower()):
            raise ApprovalError("invalid_policy_evidence", "policy_hash must be SHA-256 hex")
        repository = self._coordination.export_state()["repositories"].get(project_id)
        if not isinstance(repository, Mapping) or repository.get("enabled") is not True:
            raise ApprovalError("repository_not_registered", "project is not enabled")
        if normalize_remote(str(evidence["canonical_remote"])) != repository["canonical_remote"]:
            raise ApprovalError(
                "repository_binding_mismatch",
                "policy canonical repository does not match registration",
            )
        if evidence["git_host_repository_id"] != repository.get("git_host_repository_id"):
            raise ApprovalError(
                "repository_binding_mismatch",
                "policy Git-host repository ID does not match registration",
            )
        return evidence

    def _validate_policy_for_submission(
        self, request: Mapping[str, Any], submission: Submission
    ) -> Mapping[str, Any]:
        if request.get("organization_id") != submission.organization_id:
            raise ApprovalError(
                "organization_access_denied", "submission belongs to another organization"
            )
        if request.get("project_id") != submission.repository_id:
            raise ApprovalError("repository_access_denied", "submission belongs to another project")
        policy = self._validate_policy_evidence(
            request,
            project_id=submission.repository_id,
            target_branch=submission.target_branch,
            policy_version=submission.policy_version,
        )
        context = dict(submission.trusted_context)
        if policy.get("policy_commit") != context.get("policy_commit") or policy.get(
            "policy_hash"
        ) != context.get("policy_hash"):
            raise ApprovalError(
                "policy_binding_mismatch",
                "current protected policy bytes differ from the submitted contract",
            )
        return policy

    def _validate_handoff(
        self,
        request: Mapping[str, Any],
        actor: AgentIdentity,
        *,
        project_id: str,
        task_id: str,
        head_sha: str,
    ) -> tuple[tuple[str, ...], Mapping[str, Any], Mapping[str, Any]]:
        handoff_id = _required_string(request, "handoff_id")
        token = request.get("fencing_token")
        if isinstance(token, bool) or not isinstance(token, int) or token <= 0:
            raise ApprovalError("invalid_request", "fencing_token must be a positive integer")
        state = self._coordination.export_state()
        matching = [item for item in state["handoffs"] if item.get("handoff_id") == handoff_id]
        if len(matching) != 1:
            raise ApprovalError("handoff_not_found", "handoff is not registered")
        handoff = matching[0]
        exact = {
            "project_id": project_id,
            "task_id": task_id,
            "fencing_token": token,
            "session_id": actor.session_id,
            "agent_principal_id": actor.principal_id,
            "commit_sha": head_sha,
        }
        for field, expected in exact.items():
            if handoff.get(field) != expected:
                code = (
                    "stale_fencing_token"
                    if field == "fencing_token"
                    else "handoff_binding_mismatch"
                )
                raise ApprovalError(code, f"handoff {field} does not match submission")
        claim = state["claims"].get(f"{project_id}\0{task_id}")
        if not isinstance(claim, Mapping):
            raise ApprovalError("claim_not_found", "submission task has no current claim")
        claim_exact = {
            "claim_id": handoff["claim_id"],
            "fencing_token": token,
            "handoff_id": handoff_id,
            "session_id": actor.session_id,
            "agent_principal_id": actor.principal_id,
            "status": "handed_off",
        }
        for field, expected in claim_exact.items():
            if claim.get(field) != expected:
                code = (
                    "stale_fencing_token" if field == "fencing_token" else "claim_handoff_mismatch"
                )
                raise ApprovalError(code, f"current claim {field} does not match handoff")
        paths = tuple(str(item) for item in handoff["changed_paths"])
        supplied_paths = request.get("paths")
        if supplied_paths is not None:
            requested = _string_sequence(request, "paths", required=True)
            if sorted(set(requested)) != sorted(set(paths)):
                raise ApprovalError(
                    "handoff_binding_mismatch", "paths differ from immutable handoff"
                )
        return paths, handoff, claim

    @staticmethod
    def _service_claim_authority(
        *,
        project_id: str,
        task_id: str,
        actor: AgentIdentity,
        claim: Mapping[str, Any],
        handoff: Mapping[str, Any],
    ) -> JsonObject:
        """Return the exact service-owned claim/handoff subject.

        The coordination database and its fencing token are the autonomous
        claim CAS. Git task refs are intentionally absent: they are receipts,
        not authority.
        """

        paths = handoff.get("changed_paths")
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise ApprovalError("invalid_state", "service handoff paths are malformed")
        paths_json = canonical_json(sorted(paths))
        authority: JsonObject = {
            "schema_version": "1",
            "authority": "service-database",
            "project_id": project_id,
            "task_id": task_id,
            "claim_id": str(claim["claim_id"]),
            "claim_version": f"fencing:{claim['fencing_token']}",
            "fencing_token": int(claim["fencing_token"]),
            "lease_expires_at": str(claim["lease_expires_at"]),
            "handoff_id": str(handoff["handoff_id"]),
            "handoff_commit_sha": str(handoff["commit_sha"]),
            "handoff_paths_sha256": hashlib.sha256(paths_json.encode()).hexdigest(),
            "status": str(claim["status"]),
            "agent_principal_id": actor.principal_id,
            "session_id": actor.session_id,
            "runtime": actor.runtime,
            "vendor": actor.vendor,
            "claimed_at": str(claim["claimed_at"]),
        }
        if (
            authority["status"] != "handed_off"
            or authority["handoff_commit_sha"] != handoff.get("commit_sha")
            or authority["agent_principal_id"] != claim.get("agent_principal_id")
            or authority["session_id"] != claim.get("session_id")
            or authority["handoff_id"] != claim.get("handoff_id")
        ):
            raise ApprovalError("claim_handoff_mismatch", "service claim lineage is inconsistent")
        return authority

    def _verify_submission(
        self,
        request: Mapping[str, Any],
        *,
        organization_id: str,
        project_id: str,
        task_id: str,
        target_branch: str,
        head_sha: str,
        base_sha: str,
        target_sha: str,
        policy_version: str,
        policy: Mapping[str, Any],
        handoff_paths: tuple[str, ...],
        claim_authority: Mapping[str, Any],
        submission_kind: str,
    ) -> VerifiedSubmissionEvidence:
        gateway = self._submission_verification_gateway
        if gateway is None:
            raise ApprovalError(
                "submission_verifier_unavailable",
                "submission requires a trusted Git and deterministic-check verifier",
            )
        verification_request = SubmissionVerificationRequest(
            organization_id=organization_id,
            repository_id=project_id,
            task_id=task_id,
            target_branch=target_branch,
            head_sha=head_sha,
            base_sha=base_sha,
            target_sha=target_sha,
            policy_version=policy_version,
            policy_commit=str(policy["policy_commit"]),
            policy_hash=str(policy["policy_hash"]),
            claim_authority=copy.deepcopy(dict(claim_authority)),
            submission_kind=submission_kind,
        )
        try:
            verified = gateway.verify_submission(verification_request)
        except ApprovalError:
            raise
        except Exception as exc:
            if getattr(exc, "code", None) == "required_checks_incomplete":
                raise ApprovalError(
                    "verification_pending",
                    "trusted submission checks are not complete yet",
                ) from exc
            raise ApprovalError(
                "submission_verification_failed",
                "trusted submission verification failed closed",
            ) from exc
        if not isinstance(verified, VerifiedSubmissionEvidence):
            raise ApprovalError(
                "invalid_submission_verification",
                "submission verifier returned an invalid evidence record",
            )
        expected = (
            organization_id,
            project_id,
            task_id,
            target_branch,
            head_sha,
            base_sha,
            target_sha,
            policy_version,
            submission_kind,
        )
        observed = (
            verified.organization_id,
            verified.repository_id,
            verified.task_id,
            verified.target_branch,
            verified.head_sha,
            verified.base_sha,
            verified.target_sha,
            verified.policy_version,
            verified.submission_kind,
        )
        if observed != expected:
            raise ApprovalError(
                "submission_verification_mismatch",
                "trusted evidence is not bound to the exact submission",
            )
        if not isinstance(verified.claim_authority, Mapping) or claim_authority_json(
            verified.claim_authority
        ) != claim_authority_json(claim_authority):
            raise ApprovalError(
                "claim_authority_mismatch",
                "trusted Git evidence is not bound to the current service claim",
            )
        paths = verified.changed_paths
        if (
            not isinstance(paths, tuple)
            or not paths
            or not all(
                isinstance(path, str) and path.strip() and path == path.strip() for path in paths
            )
            or len(set(paths)) != len(paths)
        ):
            raise ApprovalError(
                "invalid_submission_verification",
                "trusted changed paths must be a non-empty unique tuple",
            )
        if sorted(paths) != sorted(handoff_paths):
            raise ApprovalError(
                "handoff_binding_mismatch",
                "immutable handoff paths differ from the Git-derived changed paths",
            )
        supplied_paths = request.get("paths")
        if supplied_paths is not None:
            hints = _string_sequence(request, "paths", required=True)
            if len(set(hints)) != len(hints) or sorted(hints) != sorted(paths):
                raise ApprovalError(
                    "submission_hint_mismatch",
                    "client path hints differ from trusted Git-derived paths",
                )
        supplied_deterministic = request.get("deterministic_checks_passed")
        if supplied_deterministic is not None and (
            not isinstance(supplied_deterministic, bool)
            or supplied_deterministic != verified.deterministic_checks_passed
        ):
            raise ApprovalError(
                "submission_hint_mismatch",
                "client deterministic-check hint differs from trusted evidence",
            )
        if not verified.deterministic_checks_passed:
            raise ApprovalError(
                "deterministic_gate_failed",
                "trusted deterministic checks did not pass",
            )
        coordination_paths = verified.coordination_metadata_paths
        expected_coordination_path = f".agents/tasks/{task_id}.json"
        if (
            not isinstance(coordination_paths, tuple)
            or coordination_paths not in {(), (expected_coordination_path,)}
            or any(path not in paths for path in coordination_paths)
            or (
                coordination_paths
                and verified.goal_contract is None
                and "ambiguous_goal" not in verified.escalation_reasons
            )
        ):
            raise ApprovalError(
                "invalid_submission_verification",
                "trusted coordination metadata binding is malformed",
            )
        if verified.submission_kind == "task_proposal" and (
            paths != (expected_coordination_path,)
            or coordination_paths != (expected_coordination_path,)
        ):
            raise ApprovalError(
                "invalid_task_proposal",
                "task proposal evidence must contain exactly one new task record",
            )
        if verified.goal_contract is not None:
            try:
                canonical_goal(verified.goal_contract)
                if verified.submission_kind == "implementation":
                    validate_goal_scope(verified.goal_contract, paths)
                validate_escalations(verified.escalation_reasons)
            except GoalContractError as exc:
                raise ApprovalError("invalid_goal_contract", str(exc)) from exc
            required = verified.required_checks
            results = verified.check_results
            if (
                not required
                or not all(isinstance(item, tuple) and len(item) == 2 for item in required)
                or not all(
                    isinstance(name, str)
                    and bool(name.strip())
                    and name == name.strip()
                    and isinstance(app_id, str)
                    and bool(app_id.strip())
                    and app_id == app_id.strip()
                    for name, app_id in required
                )
                or len(set(required)) != len(required)
                or len({name for name, _app_id in required}) != len(required)
                or len(results) != len(required)
                or not all(
                    isinstance(item, tuple)
                    and len(item) == 4
                    and all(isinstance(value, str) for value in item)
                    for item in results
                )
            ):
                raise ApprovalError(
                    "invalid_required_ci", "trusted required-CI configuration is malformed"
                )
            expected_results = {(name, app_id, head_sha, "success") for name, app_id in required}
            if set(results) != expected_results:
                raise ApprovalError(
                    "required_checks_incomplete",
                    "required CI is not an exact successful set for the candidate SHA",
                )
            if (
                not isinstance(verified.pull_request_number, int)
                or isinstance(verified.pull_request_number, bool)
                or verified.pull_request_number <= 0
                or not isinstance(verified.pull_request_node_id, str)
                or not verified.pull_request_node_id.strip()
            ):
                raise ApprovalError(
                    "pull_request_binding_required",
                    "autonomous merge requires one service-verified open pull request",
                )
        elif verified.required_checks or verified.check_results:
            raise ApprovalError(
                "invalid_goal_contract",
                "legacy submissions cannot attach autonomous merge evidence",
            )
        elif verified.escalation_reasons:
            try:
                reasons = validate_escalations(verified.escalation_reasons)
            except GoalContractError as exc:
                raise ApprovalError("invalid_goal_contract", str(exc)) from exc
            if "ambiguous_goal" not in reasons:
                raise ApprovalError(
                    "invalid_goal_contract",
                    "legacy submissions must route through explicit goal ambiguity escalation",
                )
        trusted_evidence, _ = self._normalize_verification_evidence(
            verified.verification_evidence,
            source="trusted submission verifier",
        )
        if "verification_evidence" in request:
            hinted_evidence, _ = self._normalize_verification_evidence(
                request.get("verification_evidence"),
                source="client hint",
            )
            if hinted_evidence != trusted_evidence:
                raise ApprovalError(
                    "submission_hint_mismatch",
                    "client verification hint differs from trusted evidence",
                )
        return replace(verified, verification_evidence=trusted_evidence)

    def _submission_challenge_contract(
        self,
        request: Mapping[str, Any],
        actor: AgentIdentity,
        *,
        policy: Mapping[str, Any],
        handoff: Mapping[str, Any],
        verified: VerifiedSubmissionEvidence,
    ) -> JsonObject:
        goal = canonical_goal(verified.goal_contract or {})
        required = sorted([list(item) for item in verified.required_checks])
        required_json = canonical_json(required)
        return {
            "organization_id": verified.organization_id,
            "project_id": verified.repository_id,
            "task_id": verified.task_id,
            "submission_kind": verified.submission_kind,
            "handoff_id": str(handoff["handoff_id"]),
            "fencing_token": int(handoff["fencing_token"]),
            "head_sha": verified.head_sha,
            "base_sha": verified.base_sha,
            "target_branch": verified.target_branch,
            "target_sha": verified.target_sha,
            "policy_version": verified.policy_version,
            "policy_commit": str(policy["policy_commit"]),
            "policy_hash": str(policy["policy_hash"]),
            "goal_contract": goal,
            "goal_sha256": goal_digest(goal),
            "required_check_apps": required,
            "required_ci_sha256": hashlib.sha256(required_json.encode()).hexdigest(),
            "claim_authority_sha256": claim_authority_digest(verified.claim_authority or {}),
            "successful_check_results": sorted([list(item) for item in verified.check_results]),
            "pull_request_number": verified.pull_request_number,
            "pull_request_node_id": verified.pull_request_node_id,
            "changed_paths": sorted(verified.changed_paths),
            "code_actor_principal_ids": sorted(
                set(_string_sequence(request, "code_actor_principal_ids"))
            ),
            "revision_of_submission_id": request.get("revision_of_submission_id"),
            "revert_of_submission_id": request.get("revert_of_submission_id"),
            "merge_id": request.get("merge_id"),
            "assignment_id": request.get("assignment_id"),
            "reason": request.get("reason"),
            "writer_principal_id": actor.principal_id,
            "writer_delegation_root_id": actor.delegation_root_id,
            "writer_device_id": actor.device_id,
            "writer_runtime": actor.runtime,
            "writer_model": actor.model,
            "writer_model_family": actor.model_family,
            "writer_vendor": actor.vendor,
            "writer_session_id": actor.session_id,
            "writer_credential_id": actor.credential_id,
            "reviewer_system_policy_version": REVIEWER_SYSTEM_POLICY_VERSION,
            "reviewer_system_policy_sha256": REVIEWER_SYSTEM_POLICY_SHA256,
        }

    def _issue_submission_challenge(
        self,
        request: Mapping[str, Any],
        actor: AgentIdentity,
        now: datetime,
        *,
        policy: Mapping[str, Any],
        handoff: Mapping[str, Any],
        verified: VerifiedSubmissionEvidence,
    ) -> JsonObject:
        self._require_actor_role(self._actor_claims(request), {"proposer"})
        if not actor.vendor:
            raise ApprovalError(
                "vendor_provenance_required",
                "autonomous merge requires a service-verified writer vendor",
            )
        code_actors = self._code_actors(request, actor)
        if any(not item.vendor for item in code_actors):
            raise ApprovalError(
                "vendor_provenance_required",
                "every code actor requires a service-verified vendor",
            )
        contract = self._submission_challenge_contract(
            request,
            actor,
            policy=policy,
            handoff=handoff,
            verified=verified,
        )
        challenge_id = f"goal-challenge-{secrets.token_hex(16)}"
        expires_at = now.replace(microsecond=now.microsecond) + timedelta(minutes=5)
        record: JsonObject = {
            "challenge_id": challenge_id,
            "contract": contract,
            "contract_sha256": hashlib.sha256(canonical_json(contract).encode()).hexdigest(),
            "issued_at": _timestamp(now),
            "expires_at": _timestamp(expires_at),
            "consumed_at": None,
        }
        self._submission_challenges[challenge_id] = record
        self._audit(
            "submission.challenge_issued",
            now,
            verified.repository_id,
            self._actor_claims(request),
            {
                "challenge_id": challenge_id,
                "goal_sha256": contract["goal_sha256"],
                "head_sha": contract["head_sha"],
                "target_sha": contract["target_sha"],
                "policy_commit": contract["policy_commit"],
                "required_ci_sha256": contract["required_ci_sha256"],
                "expires_at": record["expires_at"],
            },
        )
        return {
            "challenge": copy.deepcopy(record),
            "acknowledgement": {
                "challenge_id": challenge_id,
                "goal_sha256": contract["goal_sha256"],
                "verdict": "ACKNOWLEDGED",
            },
        }

    def _consume_submission_challenge(
        self,
        request: Mapping[str, Any],
        actor: AgentIdentity,
        now: datetime,
        *,
        policy: Mapping[str, Any],
        handoff: Mapping[str, Any],
        verified: VerifiedSubmissionEvidence,
    ) -> Mapping[str, Any] | None:
        challenge_id = request.get("goal_challenge_id")
        if verified.goal_contract is None:
            if challenge_id is not None or request.get("goal_acknowledgement") is not None:
                raise ApprovalError(
                    "goal_acknowledgement_mismatch",
                    "legacy submission cannot consume an autonomous goal challenge",
                )
            return None
        if not isinstance(challenge_id, str) or not challenge_id:
            raise ApprovalError(
                "goal_challenge_required",
                "goal submission requires a prepared one-time writer challenge",
            )
        record = self._submission_challenges.get(challenge_id)
        if not isinstance(record, dict):
            raise ApprovalError("goal_challenge_invalid", "goal challenge does not exist")
        if record.get("consumed_at") is not None:
            raise ApprovalError("goal_challenge_used", "goal challenge is single-use")
        try:
            expires_at = _parse_timestamp(str(record["expires_at"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise ApprovalError("invalid_state", "persisted goal challenge is malformed") from exc
        if now >= expires_at:
            raise ApprovalError("goal_challenge_expired", "goal challenge has expired")
        current = self._submission_challenge_contract(
            request,
            actor,
            policy=policy,
            handoff=handoff,
            verified=verified,
        )
        if (
            record.get("contract") != current
            or record.get("contract_sha256")
            != hashlib.sha256(canonical_json(current).encode()).hexdigest()
        ):
            raise ApprovalError(
                "goal_challenge_mismatch",
                "goal, candidate, policy, CI, code actors, or authenticated writer changed",
            )
        raw_ack = request.get("goal_acknowledgement")
        expected_ack = {
            "challenge_id": challenge_id,
            "goal_sha256": current["goal_sha256"],
            "verdict": "ACKNOWLEDGED",
        }
        if not isinstance(raw_ack, Mapping) or dict(raw_ack) != expected_ack:
            raise ApprovalError(
                "goal_acknowledgement_mismatch",
                "writer must explicitly echo the prepared goal challenge",
            )
        record["consumed_at"] = _timestamp(now)
        return current

    @staticmethod
    def _writer_goal_acknowledgement(
        actor: AgentIdentity,
        verified: VerifiedSubmissionEvidence,
        policy: Mapping[str, Any],
        challenge: Mapping[str, Any] | None,
    ) -> JsonObject | None:
        goal = verified.goal_contract
        if goal is None:
            return None
        if not actor.vendor:
            raise ApprovalError(
                "vendor_provenance_required",
                "autonomous merge requires a service-verified writer vendor",
            )
        if challenge is None:
            raise ApprovalError(
                "goal_acknowledgement_required",
                "authenticated writer must consume the canonical goal challenge",
            )
        required_json = canonical_json(sorted([list(item) for item in verified.required_checks]))
        expected: JsonObject = {
            "submission_kind": verified.submission_kind,
            "goal_sha256": goal_digest(goal),
            "head_sha": verified.head_sha,
            "base_sha": verified.base_sha,
            "target_sha": verified.target_sha,
            "target_branch": verified.target_branch,
            "policy_version": verified.policy_version,
            "policy_commit": str(policy["policy_commit"]),
            "policy_hash": str(policy["policy_hash"]),
            "required_ci_sha256": hashlib.sha256(required_json.encode()).hexdigest(),
            "claim_authority_sha256": claim_authority_digest(verified.claim_authority or {}),
            "writer_principal_id": actor.principal_id,
            "writer_runtime": actor.runtime,
            "writer_model": actor.model,
            "writer_model_family": actor.model_family,
            "writer_vendor": actor.vendor,
            "reviewer_system_policy_version": REVIEWER_SYSTEM_POLICY_VERSION,
            "reviewer_system_policy_sha256": REVIEWER_SYSTEM_POLICY_SHA256,
            "verdict": "ACKNOWLEDGED",
        }
        challenge_expected = {
            "submission_kind": expected["submission_kind"],
            "goal_sha256": expected["goal_sha256"],
            "head_sha": expected["head_sha"],
            "base_sha": expected["base_sha"],
            "target_sha": expected["target_sha"],
            "target_branch": expected["target_branch"],
            "policy_version": expected["policy_version"],
            "policy_commit": expected["policy_commit"],
            "policy_hash": expected["policy_hash"],
            "required_ci_sha256": expected["required_ci_sha256"],
            "claim_authority_sha256": expected["claim_authority_sha256"],
            "writer_principal_id": expected["writer_principal_id"],
            "writer_runtime": expected["writer_runtime"],
            "writer_model": expected["writer_model"],
            "writer_model_family": expected["writer_model_family"],
            "writer_vendor": expected["writer_vendor"],
            "reviewer_system_policy_version": expected["reviewer_system_policy_version"],
            "reviewer_system_policy_sha256": expected["reviewer_system_policy_sha256"],
        }
        if any(challenge.get(key) != value for key, value in challenge_expected.items()):
            raise ApprovalError(
                "goal_acknowledgement_mismatch",
                "prepared writer challenge differs from trusted goal, SHA, policy, CI, or identity",
            )
        return expected

    def _code_actors(
        self, request: Mapping[str, Any], proposer: AgentIdentity
    ) -> tuple[AgentIdentity, ...]:
        principal_ids = _string_sequence(request, "code_actor_principal_ids")
        actors: dict[str, AgentIdentity] = {proposer.principal_id: proposer}
        for principal_id in principal_ids:
            try:
                actors[principal_id] = self._principal_templates[principal_id]
            except KeyError as exc:
                raise ApprovalError(
                    "unknown_code_actor", "code actor is not in the trusted principal catalogue"
                ) from exc
        return tuple(actors.values())

    @staticmethod
    def _normalize_verification_evidence(raw: Any, *, source: str) -> tuple[JsonObject, str]:
        if not isinstance(raw, Mapping) or not raw:
            raise ApprovalError(
                "verification_evidence_required",
                f"{source} verification evidence must be a non-empty object",
            )
        allowed = {"hashes", "commands", "results", "metadata"}
        unknown = sorted(str(key) for key in raw if key not in allowed)
        if unknown:
            raise ApprovalError(
                "invalid_verification_evidence",
                f"verification evidence does not accept field(s): {', '.join(unknown)}",
            )
        forbidden = _find_forbidden_record_key(raw)
        if forbidden:
            raise ApprovalError(
                "sensitive_record_field",
                f"verification evidence contains prohibited field {forbidden}",
            )
        try:
            encoded = json.dumps(
                dict(raw),
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            normalized = json.loads(encoded)
        except (TypeError, ValueError) as exc:
            raise ApprovalError(
                "invalid_verification_evidence",
                "verification evidence must be JSON serializable",
            ) from exc
        if not isinstance(normalized, dict):  # pragma: no cover - guarded by Mapping
            raise ApprovalError("invalid_verification_evidence", "verification must be an object")
        return normalized, hashlib.sha256(encoded.encode()).hexdigest()

    @staticmethod
    def _trusted_assignment_context(
        *,
        policy: Mapping[str, Any],
        handoff: Mapping[str, Any],
        verification: Mapping[str, Any],
        verification_hash: str,
        verified: VerifiedSubmissionEvidence,
        writer_goal_acknowledgement: Mapping[str, Any] | None,
    ) -> tuple[tuple[str, str], ...]:
        summary = handoff.get("summary")
        if not isinstance(summary, str):
            summary = ""
        context: dict[str, str] = {
            "submission_kind": verified.submission_kind,
            "policy_commit": str(policy["policy_commit"]),
            "policy_hash": str(policy["policy_hash"]),
            "verification_evidence_sha256": verification_hash,
            "verification_evidence_json": json.dumps(
                dict(verification), sort_keys=True, separators=(",", ":")
            ),
            "claim_id": str(handoff["claim_id"]),
            "handoff_id": str(handoff["handoff_id"]),
            "fencing_token": str(handoff["fencing_token"]),
            "handoff_summary_sha256": hashlib.sha256(summary.encode()).hexdigest(),
        }
        metadata = verification.get("metadata")
        if isinstance(metadata, Mapping) and "acceptance_criteria" in metadata:
            encoded = json.dumps(
                metadata["acceptance_criteria"],
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            context["acceptance_criteria_sha256"] = hashlib.sha256(encoded.encode()).hexdigest()
            context["acceptance_criteria_json"] = encoded
        if verified.goal_contract is not None:
            goal = canonical_goal(verified.goal_contract)
            if not isinstance(verified.claim_authority, Mapping):
                raise ApprovalError(
                    "claim_authority_required",
                    "autonomous goal evidence requires service claim authority",
                )
            required = sorted([list(item) for item in verified.required_checks])
            results = sorted([list(item) for item in verified.check_results])
            required_json = canonical_json(required)
            encoded_claim_authority = claim_authority_json(verified.claim_authority)
            context.update(
                {
                    "goal_contract_sha256": goal_digest(goal),
                    "goal_contract_json": canonical_json(goal),
                    "writer_goal_acknowledgement_json": canonical_json(
                        dict(writer_goal_acknowledgement or {})
                    ),
                    "required_ci_sha256": hashlib.sha256(required_json.encode()).hexdigest(),
                    "required_ci_json": required_json,
                    "successful_ci_json": canonical_json(results),
                    "escalation_reasons_json": canonical_json(sorted(verified.escalation_reasons)),
                    "pull_request_number": str(verified.pull_request_number),
                    "pull_request_node_id": str(verified.pull_request_node_id),
                    "reviewer_system_policy_version": REVIEWER_SYSTEM_POLICY_VERSION,
                    "reviewer_system_policy_sha256": REVIEWER_SYSTEM_POLICY_SHA256,
                    "coordination_metadata_paths_json": canonical_json(
                        list(verified.coordination_metadata_paths)
                    ),
                    "claim_authority_json": encoded_claim_authority,
                    "claim_authority_sha256": claim_authority_digest(verified.claim_authority),
                }
            )
        return tuple(sorted(context.items()))

    def _worker_verification(
        self,
        request: Mapping[str, Any],
        *,
        expected_commit_sha: str,
        binding: WorkerAttestationBinding,
    ) -> WorkerVerification:
        raw = request.get("worker_verification")
        if not isinstance(raw, Mapping) or set(raw) != SIGNED_ATTESTATION_FIELDS:
            raise ApprovalError(
                "invalid_worker_verification",
                "worker_verification must contain only signed minimized evidence fields",
            )
        commit_sha = raw.get("commit_sha")
        image_digest = raw.get("image_digest")
        command_hash = raw.get("command_sha256")
        output_hash = raw.get("output_sha256")
        exit_code = raw.get("exit_code")
        timed_out = raw.get("timed_out")
        producer_id = raw.get("producer_id")
        signature = raw.get("signature")
        if not isinstance(commit_sha, str) or not _SHA_RE.fullmatch(commit_sha.lower()):
            raise ApprovalError("invalid_worker_verification", "commit_sha must be a full SHA")
        if commit_sha.lower() != expected_commit_sha:
            raise ApprovalError(
                "worker_verification_mismatch",
                "worker verification commit differs from the exact service-bound commit",
            )
        if (
            not isinstance(image_digest, str)
            or not image_digest.startswith("sha256:")
            or not _HASH_RE.fullmatch(image_digest.removeprefix("sha256:").lower())
        ):
            raise ApprovalError(
                "invalid_worker_verification", "image_digest must be a sha256 OCI digest"
            )
        if not isinstance(command_hash, str) or not _HASH_RE.fullmatch(command_hash.lower()):
            raise ApprovalError("invalid_worker_verification", "command_sha256 must be SHA-256 hex")
        if not isinstance(output_hash, str) or not _HASH_RE.fullmatch(output_hash.lower()):
            raise ApprovalError("invalid_worker_verification", "output_sha256 must be SHA-256 hex")
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            raise ApprovalError("invalid_worker_verification", "exit_code must be an integer")
        if not isinstance(timed_out, bool):
            raise ApprovalError("invalid_worker_verification", "timed_out must be boolean")
        if (
            not isinstance(producer_id, str)
            or not producer_id
            or producer_id != producer_id.strip()
            or len(producer_id) > 128
            or not isinstance(signature, str)
            or not _HASH_RE.fullmatch(signature.lower())
        ):
            raise ApprovalError(
                "invalid_worker_verification", "signed worker provenance is malformed"
            )
        verifier = self._worker_attestation_verifier
        if verifier is None:
            raise ApprovalError(
                "worker_attestation_unavailable",
                "worker evidence cannot be trusted without the service verifier",
            )
        if not verifier.verify(raw, binding):
            raise ApprovalError(
                "worker_attestation_invalid",
                "worker evidence signature or protected policy binding is invalid",
            )
        if exit_code != 0 or timed_out:
            raise ApprovalError(
                "worker_verification_failed",
                "isolated worker verification must exit zero without timing out",
            )
        return WorkerVerification(
            commit_sha=commit_sha.lower(),
            image_digest=f"sha256:{image_digest.removeprefix('sha256:').lower()}",
            command_sha256=command_hash.lower(),
            output_sha256=output_hash.lower(),
            exit_code=exit_code,
            timed_out=timed_out,
            producer_id=producer_id,
            signature=signature.lower(),
        )

    def _assignment_actor(
        self, submission_id: str, assignment_id: str, actor: AgentIdentity
    ) -> Assignment:
        matches = [
            item
            for item in self._approval.assignments(submission_id, current_only=True)
            if item.assignment_id == assignment_id
        ]
        if not matches:
            raise ApprovalError("unknown_or_stale_assignment", assignment_id)
        assignment = matches[0]
        self._assert_assignment_identity(assignment, actor)
        return assignment

    @staticmethod
    def _assert_assignment_principal(assignment: Assignment, actor: AgentIdentity) -> None:
        expected = assignment.identity
        constitutional = ConstitutionalIdentity.from_agent(
            expected,
            roles=(assignment.role.value,),
        )
        if not constitutional.matches(actor):
            raise ApprovalError(
                "assignment_identity_mismatch",
                "authenticated actor is not the assignment's constitutional worker",
            )

    @classmethod
    def _assert_assignment_identity(cls, assignment: Assignment, actor: AgentIdentity) -> None:
        cls._assert_assignment_principal(assignment, actor)
        expected = assignment.identity
        if (
            actor.session_id,
            actor.credential_id,
        ) != (
            expected.session_id,
            expected.credential_id,
        ):
            raise ApprovalError(
                "assignment_identity_mismatch", "authenticated actor is not assignment-bound"
            )

    def _governed_assignment(
        self,
        request: Mapping[str, Any],
        actor: AgentIdentity,
        *,
        require_scoped: bool = True,
    ) -> tuple[str, Assignment, Submission]:
        submission_id = _required_string(request, "submission_id")
        assignment_id = _required_string(request, "assignment_id")
        submission = self._approval.submission(submission_id)
        self._validate_policy_for_submission(request, submission)
        assignment = self._assignment_actor(submission_id, assignment_id, actor)
        if require_scoped:
            self._require_assignment_scope(request, assignment, actor)
        return submission_id, assignment, submission

    def _require_assignment_scope(
        self,
        request: Mapping[str, Any],
        assignment: Assignment,
        actor: AgentIdentity,
    ) -> None:
        record = self._assignment_credentials.get(actor.credential_id)
        if not isinstance(record, Mapping):
            raise ApprovalError(
                "assignment_credential_required",
                "operation requires the accepted assignment's scoped credential",
            )
        expected = {
            "submission_id": assignment.submission_id,
            "assignment_id": assignment.assignment_id,
            "agent_principal_id": actor.principal_id,
            "delegation_root_id": actor.delegation_root_id,
            "delegation_lineage": list(actor.delegation_lineage),
            "device_id": actor.device_id,
            "runtime": actor.runtime,
            "model": actor.model,
            "model_family": actor.model_family,
            "vendor": actor.vendor,
            "session_id": actor.session_id,
            "role": assignment.role.value,
            "head_sha": assignment.head_sha,
        }
        if any(record.get(field) != value for field, value in expected.items()):
            raise ApprovalError(
                "assignment_scope_mismatch",
                "scoped credential does not authorize this exact assignment",
            )
        if (
            request.get("credential_submission_id") != assignment.submission_id
            or request.get("credential_assignment_id") != assignment.assignment_id
        ):
            raise ApprovalError(
                "assignment_scope_mismatch", "trusted credential scope differs from operation"
            )

    def _revoke_submission_assignment_credentials(self, submission_id: str, now: datetime,
                                                *, reason: str = "submission_revised") -> None:
        """Revoke every prior-round scoped credential before a revision starts."""

        revoked_at = _timestamp(now)
        for credential_id, record in self._assignment_credentials.items():
            if record.get("submission_id") == submission_id and record.get("revoked_at") is None:
                record["revoked_at"] = revoked_at
                record["revocation_reason"] = reason
                accepted = self._accepted_assignments.get(str(record.get("assignment_id")))
                if isinstance(accepted, dict):
                    accepted["revoked_at"] = revoked_at
                # Volatile replay tokens must not survive a scope-invalidating
                # revision even inside the same process.
                for request_id, token in tuple(self._volatile_assignment_tokens.items()):
                    if hashlib.sha256(token.encode()).hexdigest() == record.get("token_hash"):
                        self._volatile_assignment_tokens.pop(request_id, None)

    @staticmethod
    def _merge_candidate_from_state(state: Mapping[str, Any]) -> VerifiedMergeCandidate:
        try:
            string_fields = (
                "candidate_id",
                "repository_id",
                "target_branch",
                "head_sha",
                "target_sha",
                "prospective_merge_sha",
                "prospective_tree_sha",
                "staging_ref",
            )
            if not all(isinstance(state.get(field), str) for field in string_fields):
                raise TypeError("candidate string field is malformed")
            if (
                not isinstance(state.get("checks"), list)
                or not isinstance(state.get("evidence"), list)
                or not isinstance(state.get("check_app_ids", []), list)
                or not isinstance(state.get("check_results", []), list)
            ):
                raise TypeError("candidate evidence field is malformed")
            return VerifiedMergeCandidate(
                candidate_id=str(state["candidate_id"]),
                repository_id=str(state["repository_id"]),
                target_branch=str(state["target_branch"]),
                head_sha=str(state["head_sha"]),
                target_sha=str(state["target_sha"]),
                prospective_merge_sha=str(state["prospective_merge_sha"]),
                prospective_tree_sha=str(state["prospective_tree_sha"]),
                staging_ref=str(state["staging_ref"]),
                checks=tuple(str(item) for item in state["checks"]),
                evidence=tuple(str(item) for item in state["evidence"]),
                check_app_ids=tuple(
                    (str(item[0]), str(item[1])) for item in state.get("check_app_ids", [])
                ),
                check_results=tuple(
                    (str(item[0]), str(item[1]), str(item[2]), str(item[3]))
                    for item in state.get("check_results", [])
                ),
            )
        except (KeyError, TypeError) as exc:
            raise ApprovalError("invalid_state", "persisted merge candidate is malformed") from exc

    @staticmethod
    def _validate_merge_candidate(
        candidate: Any,
        *,
        assignment_id: str,
        submission: Submission,
        head_sha: str,
        target_sha: str,
        require_evidence: bool,
        expected: VerifiedMergeCandidate | None = None,
    ) -> None:
        if not isinstance(candidate, VerifiedMergeCandidate):
            raise ApprovalError(
                "invalid_git_host_result", "Git-host gateway returned an invalid candidate"
            )
        exact = (
            candidate.candidate_id,
            candidate.repository_id,
            candidate.target_branch,
            candidate.head_sha,
            candidate.target_sha,
        )
        if exact != (
            assignment_id,
            submission.repository_id,
            submission.target_branch,
            head_sha,
            target_sha,
        ):
            raise ApprovalError(
                "merge_binding_mismatch",
                "Git-host candidate is not bound to the exact assignment and submission",
            )
        for value, field_name in (
            (candidate.head_sha, "head_sha"),
            (candidate.target_sha, "target_sha"),
            (candidate.prospective_merge_sha, "prospective_merge_sha"),
            (candidate.prospective_tree_sha, "prospective_tree_sha"),
        ):
            if not isinstance(value, str) or not _SHA_RE.fullmatch(value.lower()):
                raise ApprovalError(
                    "invalid_git_host_result", f"candidate {field_name} is not a full SHA"
                )
        if (
            not isinstance(candidate.staging_ref, str)
            or not candidate.staging_ref.startswith("refs/heads/agentic-integration/")
            or candidate.staging_ref.endswith("/")
        ):
            raise ApprovalError(
                "invalid_git_host_result", "candidate staging ref is outside the service namespace"
            )
        if (
            not isinstance(candidate.checks, tuple)
            or not candidate.checks
            or len(set(candidate.checks)) != len(candidate.checks)
            or not all(
                isinstance(item, str) and item.strip() and item == item.strip()
                for item in candidate.checks
            )
        ):
            raise ApprovalError(
                "missing_integration_evidence", "candidate has no exact required check set"
            )
        if (
            not isinstance(candidate.check_app_ids, tuple)
            or len(candidate.check_app_ids) != len(candidate.checks)
            or len(set(candidate.check_app_ids)) != len(candidate.check_app_ids)
            or {name for name, _app_id in candidate.check_app_ids} != set(candidate.checks)
            or not all(name and app_id for name, app_id in candidate.check_app_ids)
        ):
            raise ApprovalError(
                "invalid_required_ci", "candidate required checks lack exact app identities"
            )
        if require_evidence and (
            not isinstance(candidate.evidence, tuple)
            or not candidate.evidence
            or not all(
                isinstance(item, str) and item.strip() and item == item.strip()
                for item in candidate.evidence
            )
        ):
            raise ApprovalError(
                "missing_integration_evidence", "candidate verification returned no evidence"
            )
        if require_evidence and (
            not isinstance(candidate.check_results, tuple)
            or len(candidate.check_results) != len(candidate.check_app_ids)
        ):
            raise ApprovalError(
                "required_checks_incomplete", "candidate check results are incomplete"
            )
        if expected is not None:
            immutable = (
                "candidate_id",
                "repository_id",
                "target_branch",
                "head_sha",
                "target_sha",
                "prospective_merge_sha",
                "prospective_tree_sha",
                "staging_ref",
                "checks",
                "check_app_ids",
            )
            if any(getattr(candidate, field) != getattr(expected, field) for field in immutable):
                raise ApprovalError(
                    "merge_binding_mismatch",
                    "verified candidate differs from the service-persisted candidate",
                )

    def _reconcile_target_move(
        self,
        submission_id: str,
        assignment: Assignment,
        submission: Submission,
        candidate: VerifiedMergeCandidate,
        *,
        actor_claims: Mapping[str, Any],
        now: datetime,
    ) -> None:
        """Trust only a gateway-bound target observation and reissue integration."""

        if (
            candidate.candidate_id != assignment.assignment_id
            or candidate.repository_id != submission.repository_id
            or candidate.target_branch != submission.target_branch
            or candidate.head_sha != submission.head_sha
            or not _SHA_RE.fullmatch(candidate.target_sha.lower())
        ):
            raise ApprovalError(
                "merge_binding_mismatch",
                "Git-host target-move evidence is not bound to the current integration",
            )
        self._reconcile_target_move_sha(
            submission_id,
            assignment,
            submission,
            candidate.target_sha,
            actor_claims=actor_claims,
            now=now,
        )

    def _reconcile_target_move_sha(
        self,
        submission_id: str,
        assignment: Assignment,
        submission: Submission,
        observed_target_sha: str,
        *,
        actor_claims: Mapping[str, Any],
        now: datetime,
        authorization_id: str | None = None,
    ) -> None:
        """Persist a trusted target move and revoke every stale authority."""

        moved_target = observed_target_sha.lower()
        if not _SHA_RE.fullmatch(moved_target) or moved_target == assignment.target_sha:
            raise ApprovalError(
                "invalid_git_host_result", "Git-host returned an invalid target move"
            )
        replacement = self._approval.target_moved(submission_id, moved_target)
        self._revoke_submission_assignment_credentials(submission_id, now)
        self._merge_candidates.pop(submission_id, None)
        invalidated_authorizations: list[str] = []
        for candidate_authorization_id, metadata in self._merge_authorizations.items():
            if metadata.get("submission_id") == submission_id and metadata.get("used_at") is None:
                metadata["invalidated_at"] = _timestamp(now)
                metadata["invalidated_reason"] = "target_moved"
                invalidated_authorizations.append(candidate_authorization_id)
        self._audit(
            "merge.target_moved",
            now,
            submission.repository_id,
            actor_claims,
            {
                "submission_id": submission_id,
                "authorization_id": authorization_id,
                "old_target_sha": assignment.target_sha,
                "new_target_sha": moved_target,
                "replacement_assignment_id": (
                    replacement.assignment_id if replacement is not None else None
                ),
                "fresh_review_required": replacement is None,
                "invalidated_authorization_ids": sorted(invalidated_authorizations),
            },
        )
        raise ApprovalError(
            "target_moved",
            (
                "target branch moved; a fresh writer acknowledgement and review round are required"
                if replacement is None
                else "target branch moved; integration authority was reissued for the new target"
            ),
        )

    def _reconcile_expired_assignments(
        self,
        submission_id: str,
        submission: Submission,
        *,
        actor_claims: Mapping[str, Any],
        now: datetime,
    ) -> None:
        if self._submission_delivery_blocked(submission_id):
            return
        for reconciliation in self._approval.reconcile_expired_assignments(submission_id):
            expired = reconciliation.expired_assignment
            credential = self._assignment_credentials.get(expired.identity.credential_id)
            if isinstance(credential, dict) and credential.get("revoked_at") is None:
                credential["revoked_at"] = _timestamp(now)
                credential["revocation_reason"] = "assignment_expired"
            replacement = reconciliation.replacement_assignment
            self._audit(
                "assignment.capacity_timeout",
                now,
                submission.repository_id,
                actor_claims,
                {
                    "submission_id": submission_id,
                    "expired_assignment_id": expired.assignment_id,
                    "replacement_assignment_id": (
                        replacement.assignment_id if replacement is not None else None
                    ),
                    "resulting_state": reconciliation.resulting_state.value,
                },
            )

    def _audit(
        self,
        event_type: str,
        now: datetime,
        project_id: str,
        actor: Mapping[str, Any],
        details: Mapping[str, Any],
    ) -> None:
        self._audit_counter += 1
        self._governance_audit.append(
            {
                "audit_id": f"governance-audit-{self._audit_counter:08d}",
                "event_type": event_type,
                "project_id": project_id,
                "at": _timestamp(now),
                "human_principal_id": actor.get("human_principal_id"),
                "agent_principal_id": actor.get("agent_principal_id"),
                "session_id": actor.get("session_id"),
                "details": _jsonable(details),
            }
        )


__all__ = [
    "AssignmentCredentialIssuer",
    "GovernanceCoordinationBackend",
    "IssuedAssignmentCredential",
    "MergeCandidateRequest",
    "MergeExecutionRequest",
    "MergeExecutionResult",
    "Phase4MergeGateway",
    "SubmissionVerificationGateway",
    "SubmissionVerificationRequest",
    "TargetMovedError",
    "VerifiedMergeCandidate",
    "VerifiedSubmissionEvidence",
]
