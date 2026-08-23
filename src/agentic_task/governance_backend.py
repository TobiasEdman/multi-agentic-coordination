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
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol

from agentic_task.attestation import (
    SIGNED_ATTESTATION_FIELDS,
    WorkerAttestationBinding,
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
)
from agentic_task.backend import PROTOCOL_VERSION
from agentic_task.coordination import InMemoryCoordinationBackend
from agentic_task.governance_policy import normalize_remote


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
    "submit_change",
    "record_review",
    "adjudicate",
    "authorize_merge",
    "record_merge",
    "authorize_revert",
    "assignment_accept",
)
_EXTENSION_OPERATIONS = ("assignment_next", "assignment_accept", "approval_status")
_RETRIABLE_GOVERNANCE_ERRORS = frozenset({"verification_pending"})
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
_FORBIDDEN_RECORD_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "api_token",
        "chain_of_thought",
        "credential_secret",
        "credentials",
        "environment_dump",
        "password",
        "private_reasoning",
        "prompt",
        "prompts",
        "raw_environment",
        "reasoning",
        "secret",
        "transcript",
        "transcripts",
    }
)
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
    "assignment_next": frozenset({"submission_id", "role", "include_accepted"}),
    "assignment_accept": frozenset({"submission_id", "assignment_id"}),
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
    required_checks: tuple[str, ...]


@dataclass(frozen=True)
class MergeExecutionResult:
    observed_head_sha: str
    observed_target_sha: str
    merge_commit_sha: str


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

    STATE_VERSION = "1"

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
        self._lock = threading.RLock()
        self._idempotency: dict[str, JsonObject] = {}
        self._submission_ids: list[str] = []
        self._accepted_assignments: dict[str, JsonObject] = {}
        self._assignment_credentials: dict[str, JsonObject] = {}
        self._volatile_assignment_tokens: dict[str, str] = {}
        self._verification_evidence: dict[str, JsonObject] = {}
        self._review_worker_verifications: dict[str, JsonObject] = {}
        self._recorded_merges: dict[str, str] = {}
        self._latest_merges: dict[str, str] = {}
        self._merge_candidates: dict[str, JsonObject] = {}
        self._merge_authorizations: dict[str, JsonObject] = {}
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
        return self._coordination.heartbeat(request)

    def stop_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.stop_session(request)

    def claim(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.claim(request)

    def authorize_write(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._coordination.authorize_write(request)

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
        handoff_paths, handoff = self._validate_handoff(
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
        assignments = self._approval.assignments(submission.submission_id, current_only=True)
        self._audit(
            event_type,
            now,
            project_id,
            actor_claims,
            {
                "submission_id": submission.submission_id,
                "task_id": submission.task_id,
                "head_sha": submission.head_sha,
                "review_round": submission.review_round,
                "handoff_id": handoff["handoff_id"],
                "policy_commit": policy["policy_commit"],
                "verification_evidence_sha256": verification_hash,
            },
        )
        return {
            "submission": _jsonable(submission),
            "state": self._approval.state(submission.submission_id).value,
            "assignments": _jsonable(assignments),
            "verification_evidence_sha256": verification_hash,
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
            limitations=_string_sequence(request, "limitations"),
            request_id=_required_string(request, "request_id"),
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
        self._require_actor_role(self._actor_claims(request), {"integration"})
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
            "required_checks": list(verified.checks),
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
        return {
            "integration_attestation": _jsonable(integration),
            "authorization": _jsonable(authorization),
            "state": self._approval.state(submission_id).value,
        }

    def record_merge(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._mutate("record_merge", request, self._record_merge)

    def _record_merge(
        self, request: Mapping[str, Any], actor: AgentIdentity, now: datetime
    ) -> JsonObject:
        submission_id, assignment, submission = self._governed_assignment(request, actor)
        if assignment.purpose is not AssignmentPurpose.INTEGRATION:
            raise ApprovalError("role_separation", "only an integration assignment may merge")
        self._require_actor_role(self._actor_claims(request), {"integration"})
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
        self._approval.preflight_merge(
            submission_id,
            authorization_id,
            assignment.assignment_id,
            acting=actor,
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
            required_checks=tuple(str(item) for item in metadata["required_checks"]),
        )
        try:
            observed = self._merge_gateway.merge(execution_request)
        except Exception as exc:
            raise ApprovalError("git_host_unavailable", "Git-host merge failed closed") from exc
        if not isinstance(observed, MergeExecutionResult):
            raise ApprovalError(
                "invalid_git_host_result", "Git-host gateway returned an invalid merge result"
            )
        if observed.observed_target_sha != str(metadata["target_sha"]):
            moved_target = observed.observed_target_sha.lower()
            if not _SHA_RE.fullmatch(moved_target):
                raise ApprovalError(
                    "invalid_git_host_result", "Git-host returned an invalid target SHA"
                )
            replacement = self._approval.target_moved(submission_id, moved_target)
            metadata["invalidated_at"] = _timestamp(now)
            metadata["invalidated_reason"] = "target_moved"
            self._merge_candidates.pop(submission_id, None)
            self._audit(
                "merge.target_moved",
                now,
                submission.repository_id,
                self._actor_claims(request),
                {
                    "submission_id": submission_id,
                    "authorization_id": authorization_id,
                    "old_target_sha": metadata["target_sha"],
                    "new_target_sha": moved_target,
                    "replacement_assignment_id": replacement.assignment_id,
                },
            )
            raise ApprovalError(
                "target_moved",
                "target branch moved; integration authority was reissued for the new target",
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
        self._audit(
            "revert.authorized" if verified.signal.qualifies_for_rollback else "monitor.healthy",
            now,
            submission.repository_id,
            self._actor_claims(request),
            {
                "submission_id": submission_id,
                "assignment_id": assignment.assignment_id,
                "merge_id": attestation.merge_id,
                "signal": verified.signal.value,
                "rollback_assignment_id": rollback[0].assignment_id if rollback else None,
            },
        )
        return {
            "monitor_attestation": _jsonable(attestation),
            "revert_authorized": verified.signal.qualifies_for_rollback,
            "rollback_assignment": _jsonable(rollback[0]) if rollback else None,
            "state": self._approval.state(submission_id).value,
        }

    # -- Optional SPEC CLI extensions -----------------------------------

    def assignment_next(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return a current service-selected assignment for the exact actor."""

        with self._lock:
            try:
                self._validate_request_fields("assignment_next", request)
                actor = self._trusted_actor(request)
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
                        if assignment.identity.principal_id != actor.principal_id:
                            continue
                        if requested_role is not None and assignment.role.value != requested_role:
                            continue
                        self._assert_assignment_principal(assignment, actor)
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
        assignment_id = _required_string(request, "assignment_id")
        submission = self._approval.submission(submission_id)
        self._validate_policy_for_submission(request, submission)
        matches = [
            item
            for item in self._approval.assignments(submission_id, current_only=True)
            if item.assignment_id == assignment_id
        ]
        if not matches:
            raise ApprovalError("unknown_or_stale_assignment", assignment_id)
        assignment = matches[0]
        self._require_actor_role(self._actor_claims(request), {assignment.role.value})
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
        }

    def approval_status(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        with self._lock:
            try:
                self._validate_request_fields("approval_status", request)
                self._trusted_actor(request)
                submission_id = _required_string(request, "submission_id")
                submission = self._approval.submission(submission_id)
                self._validate_policy_for_submission(request, submission)
                self._reconcile_expired_assignments(
                    submission_id,
                    submission,
                    actor_claims=self._actor_claims(request),
                    now=self._now(),
                )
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
                return self._response(
                    {
                        "ok": True,
                        "submission_id": submission_id,
                        "state": state.value,
                        "head_sha": submission.head_sha,
                        "base_sha": submission.base_sha,
                        "target_branch": submission.target_branch,
                        "target_sha": self._approval.current_target_sha(submission_id),
                        "policy_version": submission.policy_version,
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
                        "quorum_satisfied": state in quorum_states,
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

    # -- Capabilities, audit and durable state ---------------------------

    def capabilities(self) -> Mapping[str, Any]:
        core = dict(self._coordination.capabilities())
        operations = set(core.get("operations", ()))
        operations.update(_GOVERNANCE_OPERATIONS)
        operations.update(_EXTENSION_OPERATIONS)
        features = dict(core.get("features", {}))
        features.update(
            {
                "autonomous_approval": True,
                "assignment_extensions": True,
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
                "service_policy_evidence": True,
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
                "accepted_assignments": self._accepted_assignments,
                "assignment_credentials": self._assignment_credentials,
                "verification_evidence": self._verification_evidence,
                "review_worker_verifications": self._review_worker_verifications,
                "recorded_merges": self._recorded_merges,
                "latest_merges": self._latest_merges,
                "merge_candidates": self._merge_candidates,
                "merge_authorizations": self._merge_authorizations,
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
    ) -> "GovernanceCoordinationBackend":
        if state.get("state_version") != cls.STATE_VERSION:
            raise ValueError("unsupported governance backend state version")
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
        )
        with backend._lock:
            backend._idempotency = copy.deepcopy(dict(state["idempotency"]))
            backend._submission_ids = [str(item) for item in state["submission_ids"]]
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
            backend._governance_audit = copy.deepcopy(list(state["governance_audit"]))
            backend._audit_counter = int(state["audit_counter"])
            backend._validate_restored_assignment_bindings()
        return backend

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
                    token = self._volatile_assignment_tokens.get(request_id)
                    if token is not None:
                        replay["credential"] = token
                        replay["credential_replay_available"] = True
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
            response = self._response(result, now, request_id=request_id)
            stored_response = copy.deepcopy(response)
            if operation == "assignment_accept" and response.get("ok") is True:
                token = response.get("credential")
                if isinstance(token, str):
                    self._volatile_assignment_tokens[request_id] = token
                stored_response.pop("credential", None)
                stored_response["credential_replay_available"] = False
            if not (
                response.get("ok") is False
                and response.get("error", {}).get("code") in _RETRIABLE_GOVERNANCE_ERRORS
            ):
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
        state = self._coordination.export_state()
        registered = state["identities"].get(constitutional.principal_id)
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
        session = state["sessions"].get(values["session_id"])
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
        if polling_credential_id in state["revoked_credentials"]:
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
        if scoped_credential:
            return live_identity
        return live_identity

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
        return self._validate_policy_evidence(
            request,
            project_id=submission.repository_id,
            target_branch=submission.target_branch,
            policy_version=submission.policy_version,
        )

    def _validate_handoff(
        self,
        request: Mapping[str, Any],
        actor: AgentIdentity,
        *,
        project_id: str,
        task_id: str,
        head_sha: str,
    ) -> tuple[tuple[str, ...], Mapping[str, Any]]:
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
        return paths, handoff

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
        )
        if observed != expected:
            raise ApprovalError(
                "submission_verification_mismatch",
                "trusted evidence is not bound to the exact submission",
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
    ) -> tuple[tuple[str, str], ...]:
        summary = handoff.get("summary")
        if not isinstance(summary, str):
            summary = ""
        context: dict[str, str] = {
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

    def _revoke_submission_assignment_credentials(self, submission_id: str, now: datetime) -> None:
        """Revoke every prior-round scoped credential before a revision starts."""

        revoked_at = _timestamp(now)
        for credential_id, record in self._assignment_credentials.items():
            if record.get("submission_id") == submission_id and record.get("revoked_at") is None:
                record["revoked_at"] = revoked_at
                record["revocation_reason"] = "submission_revised"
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
            if not isinstance(state.get("checks"), list) or not isinstance(
                state.get("evidence"), list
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
        replacement = self._approval.target_moved(submission_id, candidate.target_sha)
        self._merge_candidates.pop(submission_id, None)
        self._audit(
            "merge.target_moved",
            now,
            submission.repository_id,
            actor_claims,
            {
                "submission_id": submission_id,
                "old_target_sha": assignment.target_sha,
                "new_target_sha": candidate.target_sha,
                "replacement_assignment_id": replacement.assignment_id,
            },
        )
        raise ApprovalError(
            "target_moved",
            "target branch moved; integration authority was reissued for the new target",
        )

    def _reconcile_expired_assignments(
        self,
        submission_id: str,
        submission: Submission,
        *,
        actor_claims: Mapping[str, Any],
        now: datetime,
    ) -> None:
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
    "VerifiedMergeCandidate",
    "VerifiedSubmissionEvidence",
]
