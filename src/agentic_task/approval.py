"""Deterministic autonomous-review and integration state machine.

This module models the authority decisions described by the multi-user
governance specification.  It deliberately has no transport, database, Git,
or worker-launching concerns: a service implementation can persist the frozen
records produced here inside its own transaction boundary.

Random selection material and time are injected so the same adversarial
scenarios can be reproduced without model or network calls.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from itertools import product
from typing import Callable, Iterable, Mapping, Sequence

from agentic_task.comms_protocol import PeopleRule, review_counts
from agentic_task.goal_contract import (
    ESCALATION_REASONS,
    GoalContractError,
    canonical_goal,
)
from agentic_task.protected_paths import is_protected_control_path
from agentic_task.reviewer_policy import (
    REVIEWER_SYSTEM_POLICY_SHA256,
    REVIEWER_SYSTEM_POLICY_VERSION,
)


class ApprovalError(RuntimeError):
    """A stable, machine-readable state-machine rejection."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class RiskTier(str, Enum):
    ORDINARY = "ordinary"
    SECURITY_GOVERNANCE = "security_governance"


class Role(str, Enum):
    CORRECTNESS = "correctness"
    SECURITY = "security"
    ADJUDICATOR = "adjudicator"
    INTEGRATION = "integration"
    MONITOR = "monitor"
    ROLLBACK = "rollback"


class Verdict(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"


class AdjudicationDecision(str, Enum):
    SUSTAIN = "sustain"
    DISMISS = "dismiss"


class AssignmentPurpose(str, Enum):
    PRIMARY_REVIEW = "primary_review"
    REPLACEMENT_REVIEW = "replacement_review"
    ADJUDICATION = "adjudication"
    INTEGRATION = "integration"
    MONITOR = "monitor"
    ROLLBACK = "rollback"


class SubmissionState(str, Enum):
    SUBMITTED = "submitted"
    REVIEWING = "reviewing"
    REJECTED_FOR_REVISION = "rejected_for_revision"
    ADJUDICATION_PENDING = "adjudication_pending"
    REPLACEMENT_REVIEWING = "replacement_reviewing"
    QUORUM_SATISFIED = "quorum_satisfied"
    INTEGRATION_PENDING = "integration_pending"
    INTEGRATING = "integrating"
    MERGE_AUTHORIZED = "merge_authorized"
    MERGED = "merged"
    MONITORING = "monitoring"
    ROLLBACK_PENDING = "rollback_pending"
    ROLLBACK_PROPOSING = "rollback_proposing"
    BLOCKED_QUORUM = "blocked_quorum"
    BLOCKED_CAPACITY = "blocked_capacity"
    HUMAN_ESCALATION_REQUIRED = "human_escalation_required"
    SUPERSEDED = "superseded"
    REVERTED = "reverted"
    CLOSED = "closed"


class MonitorSignal(str, Enum):
    HEALTHY = "healthy"
    REQUIRED_CI_FAILURE = "required_ci_failure"
    PROTECTED_BRANCH_INTEGRITY_FAILURE = "protected_branch_integrity_failure"
    DEPLOYMENT_HEALTH_THRESHOLD = "deployment_health_threshold"

    @property
    def qualifies_for_rollback(self) -> bool:
        return self is not MonitorSignal.HEALTHY


_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_HASH_RE = re.compile(r"[0-9a-f]{64}\Z")
_TRUSTED_CONTEXT_KEYS = frozenset(
    {
        "submission_kind",
        "policy_commit",
        "policy_hash",
        "verification_evidence_sha256",
        "verification_evidence_json",
        "claim_id",
        "handoff_id",
        "fencing_token",
        "handoff_summary_sha256",
        "acceptance_criteria_sha256",
        "acceptance_criteria_json",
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
)


def _require_sha(value: str, field_name: str) -> str:
    normalized = value.lower()
    if not _SHA_RE.fullmatch(normalized):
        raise ApprovalError("invalid_sha", f"{field_name} must be a full 40- or 64-digit hex SHA")
    return normalized


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _random_nonce() -> bytes:
    return secrets.token_bytes(32)


def _canonical_hash(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _trusted_context(value: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    context = tuple(value)
    if (
        not all(isinstance(pair, tuple) and len(pair) == 2 for pair in context)
        or len({pair[0] for pair in context}) != len(context)
        or any(
            key not in _TRUSTED_CONTEXT_KEYS
            or not isinstance(item, str)
            or not item.strip()
            or item != item.strip()
            for key, item in context
        )
    ):
        raise ApprovalError("invalid_submission", "trusted assignment context is malformed")
    return tuple(sorted(context))


@dataclass(frozen=True)
class AgentIdentity:
    """Trusted identity attributes bound by worker/session registration.

    ``delegation_lineage`` contains persistent principal IDs of ancestors,
    from the delegation root toward the immediate parent.  Runtime and model
    labels are provenance only and never create a new independent identity.
    """

    principal_id: str
    delegation_root_id: str
    delegation_lineage: tuple[str, ...]
    device_id: str
    runtime: str
    model: str
    model_family: str
    session_id: str
    credential_id: str
    vendor: str = ""

    def __post_init__(self) -> None:
        required = (
            self.principal_id,
            self.delegation_root_id,
            self.device_id,
            self.runtime,
            self.model,
            self.model_family,
            self.session_id,
            self.credential_id,
        )
        if any(not item for item in required):
            raise ApprovalError("invalid_identity", "identity fields may not be empty")
        if any(
            not isinstance(item, str) or not item or item != item.strip()
            for item in self.delegation_lineage
        ):
            raise ApprovalError("invalid_identity", "delegation lineage is malformed")


@dataclass(frozen=True)
class ConstitutionalIdentity:
    """Stable authority attributes that survive session and credential rotation.

    ``AgentIdentity`` is the authenticated, live binding used for one service
    request.  This record is the independently configured principal binding:
    it deliberately has no session or credential ID.  ``model`` is the
    currently configured provenance constraint used to authenticate a live
    session; it is not part of persistent identity or independence.  The
    stable ``model_family`` is.  Roles are strings because ``proposer`` is
    constitutional authority but is not a review :class:`Role`.
    """

    principal_id: str
    delegation_root_id: str
    delegation_lineage: tuple[str, ...]
    device_id: str
    runtime: str
    model: str
    model_family: str
    roles: frozenset[str]
    vendor: str = ""

    def __post_init__(self) -> None:
        required = (
            self.principal_id,
            self.delegation_root_id,
            self.device_id,
            self.runtime,
            self.model,
            self.model_family,
        )
        if any(not isinstance(item, str) or not item or item != item.strip() for item in required):
            raise ApprovalError("invalid_identity", "constitutional identity is malformed")
        if any(
            not isinstance(item, str) or not item or item != item.strip()
            for item in self.delegation_lineage
        ):
            raise ApprovalError("invalid_identity", "delegation lineage is malformed")
        if not self.roles or any(
            not isinstance(role, str) or not role or role != role.strip() for role in self.roles
        ):
            raise ApprovalError("invalid_identity", "constitutional roles are malformed")

    @classmethod
    def from_agent(
        cls,
        identity: AgentIdentity,
        *,
        roles: Iterable[str],
    ) -> ConstitutionalIdentity:
        """Discard live authentication material from a configured identity."""

        return cls(
            principal_id=identity.principal_id,
            delegation_root_id=identity.delegation_root_id,
            delegation_lineage=identity.delegation_lineage,
            device_id=identity.device_id,
            runtime=identity.runtime,
            model=identity.model,
            model_family=identity.model_family,
            roles=frozenset(roles),
            vendor=identity.vendor,
        )

    def bind(self, *, session_id: str, credential_id: str) -> AgentIdentity:
        """Create one live identity only after the backend authenticates it."""

        return AgentIdentity(
            principal_id=self.principal_id,
            delegation_root_id=self.delegation_root_id,
            delegation_lineage=self.delegation_lineage,
            device_id=self.device_id,
            runtime=self.runtime,
            model=self.model,
            model_family=self.model_family,
            session_id=session_id,
            credential_id=credential_id,
            vendor=self.vendor,
        )

    def matches(self, identity: AgentIdentity) -> bool:
        """Return whether a live identity has this exact stable provenance."""

        return _constitutional_key(identity) == _constitutional_key(self)


@dataclass(frozen=True)
class WorkerRegistration:
    worker_id: str
    identity: AgentIdentity
    roles: frozenset[Role]
    repository_ids: frozenset[str] = frozenset()
    model_family_verified: bool = True
    available: bool = True

    def __post_init__(self) -> None:
        if not self.worker_id or not self.roles:
            raise ApprovalError("invalid_worker", "worker ID and at least one role are required")


@dataclass(frozen=True)
class EvidenceStatus:
    deterministic_checks_passed: bool = True
    claim_valid: bool = True
    handoff_valid: bool = True
    identity_valid: bool = True
    policy_active: bool = True
    fencing_token_valid: bool = True
    protected_branch_checks_passed: bool = True

    @property
    def pre_review_valid(self) -> bool:
        return all(
            (
                self.deterministic_checks_passed,
                self.claim_valid,
                self.handoff_valid,
                self.identity_valid,
                self.policy_active,
                self.fencing_token_valid,
            )
        )

    @property
    def merge_valid(self) -> bool:
        return self.pre_review_valid and self.protected_branch_checks_passed


@dataclass(frozen=True)
class SubmissionRequest:
    organization_id: str
    repository_id: str
    task_id: str
    proposer: AgentIdentity
    head_sha: str
    base_sha: str
    target_branch: str
    target_sha: str
    policy_version: str
    paths: tuple[str, ...]
    evidence: EvidenceStatus = EvidenceStatus()
    code_actors: tuple[AgentIdentity, ...] = ()
    reverts_merge_id: str | None = None
    trusted_context: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Submission:
    submission_id: str
    lineage_id: str
    organization_id: str
    repository_id: str
    task_id: str
    proposer: AgentIdentity
    head_sha: str
    base_sha: str
    target_branch: str
    target_sha: str
    policy_version: str
    paths: tuple[str, ...]
    risk_tier: RiskTier
    risk_reason: str
    evidence: EvidenceStatus
    code_actors: tuple[AgentIdentity, ...]
    review_round: int
    accepted_at: datetime
    reverts_merge_id: str | None = None
    trusted_context: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Assignment:
    assignment_id: str
    submission_id: str
    review_round: int
    role: Role
    purpose: AssignmentPurpose
    worker_id: str
    identity: AgentIdentity
    head_sha: str
    base_sha: str
    target_branch: str
    target_sha: str
    policy_version: str
    cohort_id: str
    input_bundle_hash: str
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class CapacityReconciliation:
    """An expired assignment and its bounded service-selected replacement."""

    expired_assignment: Assignment
    replacement_assignment: Assignment | None
    resulting_state: SubmissionState


@dataclass(frozen=True)
class SelectionAudit:
    submission_id: str
    review_round: int
    role: Role
    purpose: AssignmentPurpose
    cohort_id: str
    nonce_commitment: str
    eligibility_set_hash: str
    selected_worker_id: str
    reason: str
    selected_at: datetime


@dataclass(frozen=True)
class ReviewFinding:
    finding_id: str
    summary: str
    blocking: bool = True

    def __post_init__(self) -> None:
        if not self.finding_id or not self.summary.strip():
            raise ApprovalError("invalid_finding", "findings require an ID and actionable summary")


@dataclass(frozen=True)
class ReviewAttestation:
    attestation_id: str
    organization_id: str
    repository_id: str
    task_id: str
    submission_id: str
    policy_version: str
    reviewer: AgentIdentity
    role: Role
    head_sha: str
    base_sha: str
    target_branch: str
    target_sha: str
    checks: tuple[str, ...]
    evidence: tuple[str, ...]
    verdict: Verdict
    findings: tuple[ReviewFinding, ...]
    limitations: tuple[str, ...]
    timestamp: datetime
    expires_at: datetime
    request_id: str
    integrity_hash: str
    goal_sha256: str | None = None
    reviewed_sha: str | None = None
    goal_acknowledgement_verdict: str | None = None
    reviewer_vendor: str | None = None
    required_ci_sha256: str | None = None
    policy_commit: str | None = None
    policy_hash: str | None = None
    reviewer_system_policy_version: str | None = None
    reviewer_system_policy_sha256: str | None = None


@dataclass(frozen=True)
class AdjudicationAttestation:
    attestation_id: str
    submission_id: str
    head_sha: str
    adjudicator: AgentIdentity
    decisions: tuple[tuple[str, AdjudicationDecision], ...]
    counterevidence_hash: str
    timestamp: datetime
    request_id: str
    integrity_hash: str


@dataclass(frozen=True)
class WorkerVerification:
    """Minimized evidence emitted by the assigned isolated integration worker."""

    commit_sha: str
    image_digest: str
    command_sha256: str
    output_sha256: str
    exit_code: int
    timed_out: bool
    producer_id: str
    signature: str

    def __post_init__(self) -> None:
        if not _SHA_RE.fullmatch(self.commit_sha.lower()):
            raise ApprovalError("invalid_worker_verification", "commit SHA is invalid")
        if not self.image_digest.startswith("sha256:") or not _HASH_RE.fullmatch(
            self.image_digest.removeprefix("sha256:").lower()
        ):
            raise ApprovalError("invalid_worker_verification", "image digest is invalid")
        if not _HASH_RE.fullmatch(self.command_sha256.lower()) or not _HASH_RE.fullmatch(
            self.output_sha256.lower()
        ):
            raise ApprovalError("invalid_worker_verification", "worker evidence hash is invalid")
        if isinstance(self.exit_code, bool) or not isinstance(self.exit_code, int):
            raise ApprovalError("invalid_worker_verification", "exit code is invalid")
        if not isinstance(self.timed_out, bool):
            raise ApprovalError("invalid_worker_verification", "timeout flag is invalid")
        if (
            not self.producer_id
            or self.producer_id != self.producer_id.strip()
            or len(self.producer_id) > 128
            or any(ord(character) < 0x21 or ord(character) > 0x7E for character in self.producer_id)
            or not _HASH_RE.fullmatch(self.signature.lower())
        ):
            raise ApprovalError(
                "invalid_worker_verification", "worker attestation provenance is invalid"
            )


@dataclass(frozen=True)
class IntegrationAttestation:
    attestation_id: str
    submission_id: str
    head_sha: str
    target_sha: str
    prospective_merge_sha: str
    integrator: AgentIdentity
    checks: tuple[str, ...]
    evidence: tuple[str, ...]
    worker_verification: WorkerVerification
    timestamp: datetime
    expires_at: datetime
    request_id: str
    integrity_hash: str
    goal_sha256: str | None = None
    required_ci_sha256: str | None = None
    policy_commit: str | None = None
    policy_hash: str | None = None
    reviewer_system_policy_version: str | None = None
    reviewer_system_policy_sha256: str | None = None


@dataclass(frozen=True)
class MergeAuthorization:
    authorization_id: str
    submission_id: str
    head_sha: str
    target_sha: str
    prospective_merge_sha: str
    integration_assignment_id: str
    issued_at: datetime
    expires_at: datetime
    goal_sha256: str | None = None
    required_ci_sha256: str | None = None
    policy_commit: str | None = None
    policy_hash: str | None = None
    autonomous: bool = False
    reviewer_system_policy_version: str | None = None
    reviewer_system_policy_sha256: str | None = None


@dataclass(frozen=True)
class MergeRecord:
    merge_id: str
    submission_id: str
    head_sha: str
    previous_target_sha: str
    merge_commit_sha: str
    authorization_id: str
    merged_at: datetime


@dataclass(frozen=True)
class MonitorAttestation:
    attestation_id: str
    merge_id: str
    monitor: AgentIdentity
    signal: MonitorSignal
    evidence: tuple[str, ...]
    timestamp: datetime
    request_id: str
    integrity_hash: str


DEFAULT_HIGH_RISK_PATTERNS = (
    ".agents/**",
    ".github/workflows/**",
    "hooks/**",
    "schemas/**",
    "deploy/**",
    "deployment/**",
    "**/*auth*",
    "*auth*",
    "**/*credential*",
    "*credential*",
    "**/*secret*",
    "*secret*",
    "**/*security*",
    "*security*",
    "**/*governance*",
    "*governance*",
    "**/*policy*",
    "*policy*",
    "src/agentic_task/approval.py",
    "src/agentic_task/backend.py",
    "src/agentic_task/governance_policy.py",
)


def classify_risk(
    paths: Sequence[str],
    high_risk_patterns: Sequence[str] = DEFAULT_HIGH_RISK_PATTERNS,
) -> tuple[RiskTier, str]:
    """Classify conservatively; malformed or missing scope selects high risk."""
    if not paths:
        return RiskTier.SECURITY_GOVERNANCE, "empty or unknown changed-path set"
    normalized: list[str] = []
    for raw in paths:
        path = raw.strip().replace("\\", "/")
        if not path or path.startswith("/") or ".." in path.split("/"):
            return RiskTier.SECURITY_GOVERNANCE, f"ambiguous changed path: {raw!r}"
        normalized.append(path.lower())
    for path in normalized:
        if is_protected_control_path(path):
            return (
                RiskTier.SECURITY_GOVERNANCE,
                f"{path} is a protected control-plane path",
            )
        for pattern in high_risk_patterns:
            if fnmatch.fnmatchcase(path, pattern.lower()):
                return RiskTier.SECURITY_GOVERNANCE, f"{path} matches {pattern}"
    return RiskTier.ORDINARY, "no security or governance policy surface matched"


def _risk_paths(
    paths: Sequence[str],
    trusted_context: Sequence[tuple[str, str]],
    task_id: str,
) -> tuple[str, ...]:
    """Exclude only service-verified claim metadata from risk classification."""

    context = dict(trusted_context)
    encoded = context.get("coordination_metadata_paths_json")
    if encoded is None:
        return tuple(paths)
    try:
        coordination_paths = json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise ApprovalError(
            "invalid_submission", "coordination metadata binding is malformed"
        ) from exc
    expected = f".agents/tasks/{task_id}.json"
    if (
        "goal_contract_sha256" not in context
        or coordination_paths not in ([], [expected])
        or any(path not in paths for path in coordination_paths)
    ):
        raise ApprovalError(
            "invalid_submission", "coordination metadata binding is not exact"
        )
    submission_kind = context.get("submission_kind", "implementation")
    if submission_kind == "task_proposal":
        if coordination_paths != [expected] or list(paths) != [expected]:
            raise ApprovalError(
                "invalid_submission", "task proposal is not an exact task-only change"
            )
        try:
            goal = json.loads(context["goal_contract_json"])
            scope = canonical_goal(goal)["scope"]
        except (KeyError, TypeError, ValueError, GoalContractError) as exc:
            raise ApprovalError(
                "invalid_submission", "task proposal goal scope is malformed"
            ) from exc
        return tuple(path for path in scope if path != expected)
    if submission_kind != "implementation":
        raise ApprovalError("invalid_submission", "submission kind is malformed")
    excluded = set(coordination_paths)
    return tuple(path for path in paths if path not in excluded)


def _constitutional_key(
    identity: AgentIdentity | ConstitutionalIdentity,
) -> tuple[str, str, tuple[str, ...], str, str, str, str]:
    """Canonical stable identity key; excludes session, credential and roles."""

    return (
        identity.principal_id,
        identity.delegation_root_id,
        identity.delegation_lineage,
        identity.device_id,
        identity.runtime,
        identity.model_family,
        identity.vendor,
    )


def _same_constitutional_identity(a: AgentIdentity, b: AgentIdentity) -> bool:
    return _constitutional_key(a) == _constitutional_key(b)


def _related(a: AgentIdentity, b: AgentIdentity) -> bool:
    return (
        a.principal_id == b.principal_id
        or a.delegation_root_id == b.delegation_root_id
        or a.principal_id in b.delegation_lineage
        or b.principal_id in a.delegation_lineage
    )


def _people_independent(
    a: AgentIdentity,
    b: AgentIdentity,
    rule: PeopleRule | None,
    people_of: Mapping[str, str],
) -> bool:
    """The roster's additive part of independence (plan section 3).

    With no rule or one person it adds nothing. With two or more people a
    pair that is already structurally independent must also be directed by
    different people, or, from one person, come from another vendor (V>=2)
    or another model family (V=1). An agent principal with no person in
    ``people_of`` is never "another person".
    """
    if rule is None or rule.single_person:
        return True
    person_a, person_b = people_of.get(a.principal_id), people_of.get(b.principal_id)
    return review_counts(
        rule,
        other_runtime=True,
        other_person=(
            isinstance(person_a, str) and isinstance(person_b, str)
            and bool(person_a) and bool(person_b)
            and person_a.casefold() != person_b.casefold()
        ),
        other_vendor=bool(a.vendor) and bool(b.vendor) and a.vendor != b.vendor,
        other_model=a.model_family != b.model_family,
    )


def _independent(
    a: AgentIdentity,
    b: AgentIdentity,
    *,
    require_model_diversity: bool = False,
    people_rule: PeopleRule | None = None,
    people_of: Mapping[str, str] | None = None,
) -> bool:
    """Structural independence; vendor labels never create it.

    Vendor is deliberately absent from the structural part: a vendor relabel
    of an otherwise shared identity must never manufacture independence.
    The people rule is layered on top and can only refuse more: with two or
    more people on the roster a vendor difference is one of the ways a
    same-person pair may still count, never a way around the checks below.
    """

    if _related(a, b):
        return False
    if a.session_id == b.session_id or a.credential_id == b.credential_id:
        return False
    if a.device_id == b.device_id and a.model_family == b.model_family:
        # The same model family running on the same device is one runtime
        # installation regardless of what vendor string it claims.
        return False
    if require_model_diversity and a.model_family == b.model_family:
        return False
    if not _people_independent(a, b, people_rule, people_of or {}):
        return False
    return True


def _decode_people_rule(value: object) -> PeopleRule | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) not in (
        {"people", "vendors"}, {"people", "vendors", "tier"},
    ):
        raise ApprovalError("invalid_state", "people rule is malformed")
    try:
        return PeopleRule(
            people=value["people"], vendors=value["vendors"],  # type: ignore[arg-type]
            tier=value.get("tier", 3),  # type: ignore[arg-type]
        )
    except ValueError as exc:
        raise ApprovalError("invalid_state", "people rule is malformed") from exc


@dataclass
class _SubmissionRecord:
    snapshots: list[Submission]
    state: SubmissionState
    nonce: bytes
    nonce_commitment: str
    cohort_id: str
    current_target_sha: str
    slot_workers: dict[Role, str] = field(default_factory=dict)
    assignments: dict[str, Assignment] = field(default_factory=dict)
    assignment_bundles: dict[str, dict[str, object]] = field(default_factory=dict)
    current_assignments: dict[Role, str] = field(default_factory=dict)
    terminal_assignments: set[str] = field(default_factory=set)
    review_attestations: dict[str, ReviewAttestation] = field(default_factory=dict)
    effective_reviews: dict[Role, str] = field(default_factory=dict)
    rejected_reviews: dict[Role, str] = field(default_factory=dict)
    dismissed_findings: set[str] = field(default_factory=set)
    adjudication_used_rounds: set[int] = field(default_factory=set)
    disputed_findings: set[str] = field(default_factory=set)
    counterevidence_hash: str = ""
    counterevidence: tuple[str, ...] = ()
    adjudication_assignment_id: str | None = None
    adjudication: AdjudicationAttestation | None = None
    integration_worker_id: str | None = None
    integration_assignment_id: str | None = None
    integration_attestation: IntegrationAttestation | None = None
    authorization: MergeAuthorization | None = None
    authorization_used: bool = False
    merge: MergeRecord | None = None
    monitor_worker_id: str | None = None
    monitor_assignment_id: str | None = None
    monitor_attestation: MonitorAttestation | None = None
    rollback_worker_id: str | None = None
    rollback_assignment_id: str | None = None
    revert_submission_id: str | None = None
    capacity_reassignments: dict[str, int] = field(default_factory=dict)
    selection_audits: list[SelectionAudit] = field(default_factory=list)
    human_escalation_reasons: set[str] = field(default_factory=set)

    @property
    def submission(self) -> Submission:
        return self.snapshots[-1]


class ApprovalEngine:
    """Pure service-side authority and workflow state machine."""

    def __init__(
        self,
        workers: Iterable[WorkerRegistration],
        *,
        clock: Callable[[], datetime] = _utc_now,
        nonce_source: Callable[[], bytes] = _random_nonce,
        selection_secret: bytes | None = None,
        allowed_model_families: Iterable[str] = (),
        assignment_ttl: timedelta = timedelta(minutes=15),
        attestation_ttl: timedelta = timedelta(hours=1),
        merge_authorization_ttl: timedelta = timedelta(minutes=5),
        high_risk_patterns: Sequence[str] = DEFAULT_HIGH_RISK_PATTERNS,
        people_rule: PeopleRule | None = None,
        people_of: Mapping[str, str] | None = None,
    ) -> None:
        registrations = tuple(workers)
        if len({worker.worker_id for worker in registrations}) != len(registrations):
            raise ApprovalError("duplicate_worker", "worker registration IDs must be unique")
        self._workers = {worker.worker_id: worker for worker in registrations}
        self._clock = clock
        self._nonce_source = nonce_source
        self._selection_secret = selection_secret or secrets.token_bytes(32)
        self._allowed_model_families = frozenset(allowed_model_families)
        self._assignment_ttl = assignment_ttl
        self._attestation_ttl = attestation_ttl
        self._merge_authorization_ttl = merge_authorization_ttl
        self._high_risk_patterns = tuple(high_risk_patterns)
        # The repository's people (P) and vendors (V) from its protected base,
        # and the person behind each agent principal. None: the rule as it was
        # before the roster, unchanged.
        if people_rule is not None and not isinstance(people_rule, PeopleRule):
            raise ApprovalError("invalid_people_rule", "people rule is malformed")
        self._people_rule = people_rule
        # Only real person names map: a principal mapped to None or "" has no
        # person, rather than a pseudo-person "None" that differs from everyone.
        self._people_of = {
            str(key): value for key, value in dict(people_of or {}).items()
            if isinstance(value, str) and value.strip()
        }
        self._records: dict[str, _SubmissionRecord] = {}
        self._ids: dict[str, int] = {}
        self._merge_to_submission: dict[str, str] = {}

    def _independent_of(
        self, a: AgentIdentity, b: AgentIdentity, *, require_model_diversity: bool = False,
    ) -> bool:
        return _independent(
            a, b, require_model_diversity=require_model_diversity,
            people_rule=self._people_rule, people_of=self._people_of,
        )

    def _next_id(self, prefix: str) -> str:
        self._ids[prefix] = self._ids.get(prefix, 0) + 1
        return f"{prefix}-{self._ids[prefix]}"

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ApprovalError(
                "invalid_clock", "service clock must return a timezone-aware datetime"
            )
        return value.astimezone(timezone.utc)

    def _integrity_tag(self, value: object) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
        return hmac.new(
            self._selection_secret,
            b"multi-agentic-attestation-v1\0" + encoded,
            hashlib.sha256,
        ).hexdigest()

    def export_state(self) -> dict[str, object]:
        """Export durable JSON state without exporting the service signing secret."""
        return {
            # Canonical unordered collections must not reuse historical v1
            # snapshot hashes when a legacy export used another item order.
            "state_version": "2",
            "workers": _encode_state(tuple(self._workers.values())),
            "allowed_model_families": sorted(self._allowed_model_families),
            "assignment_ttl_seconds": self._assignment_ttl.total_seconds(),
            "attestation_ttl_seconds": self._attestation_ttl.total_seconds(),
            "merge_authorization_ttl_seconds": self._merge_authorization_ttl.total_seconds(),
            "high_risk_patterns": list(self._high_risk_patterns),
            "records": _encode_state(self._records),
            "ids": dict(self._ids),
            "merge_to_submission": dict(self._merge_to_submission),
            # Exported only when set, so a state without a roster is
            # byte-identical to the state this engine wrote before one existed.
            **(
                {
                    "people_rule": {
                        "people": self._people_rule.people,
                        "vendors": self._people_rule.vendors,
                        "tier": self._people_rule.tier,
                    },
                    "people_of": dict(sorted(self._people_of.items())),
                }
                if self._people_rule is not None
                else {}
            ),
        }

    @classmethod
    def from_state(
        cls,
        state: Mapping[str, object],
        *,
        selection_secret: bytes,
        clock: Callable[[], datetime] = _utc_now,
        nonce_source: Callable[[], bytes] = _random_nonce,
    ) -> "ApprovalEngine":
        """Restore state while requiring the service secret from its secret store."""
        if state.get("state_version") not in ("1", "2"):
            raise ApprovalError("state_version_mismatch", "unsupported approval state")
        workers = _decode_state(state["workers"])
        if not isinstance(workers, tuple) or not all(
            isinstance(worker, WorkerRegistration) for worker in workers
        ):
            raise ApprovalError("invalid_state", "worker registrations are malformed")
        engine = cls(
            workers,
            clock=clock,
            nonce_source=nonce_source,
            selection_secret=selection_secret,
            allowed_model_families=state["allowed_model_families"],  # type: ignore[arg-type]
            assignment_ttl=timedelta(seconds=float(state["assignment_ttl_seconds"])),
            attestation_ttl=timedelta(seconds=float(state["attestation_ttl_seconds"])),
            merge_authorization_ttl=timedelta(
                seconds=float(state["merge_authorization_ttl_seconds"])
            ),
            high_risk_patterns=state["high_risk_patterns"],  # type: ignore[arg-type]
            people_rule=_decode_people_rule(state.get("people_rule")),
            people_of=state.get("people_of") or {},  # type: ignore[arg-type]
        )
        if ("people_rule" in state) != ("people_of" in state):
            raise ApprovalError("invalid_state", "people rule and people map travel together")
        records = _decode_state(state["records"])
        if not isinstance(records, dict) or not all(
            isinstance(record, _SubmissionRecord) for record in records.values()
        ):
            raise ApprovalError("invalid_state", "submission records are malformed")
        engine._records = records
        for submission_id, record in records.items():
            if bool(record.human_escalation_reasons) != (
                record.state is SubmissionState.HUMAN_ESCALATION_REQUIRED
            ):
                raise ApprovalError(
                    "invalid_state",
                    "human escalation state and durable reasons are inconsistent",
                )
            for assignment_id in record.assignments:
                try:
                    engine.assignment_input_bundle(str(submission_id), assignment_id)
                except ApprovalError as exc:
                    raise ApprovalError(
                        "input_bundle_integrity_failure",
                        f"assignment {assignment_id} failed persisted input verification",
                    ) from exc
        engine._ids = {str(key): int(value) for key, value in dict(state["ids"]).items()}  # type: ignore[arg-type]
        engine._merge_to_submission = {
            str(key): str(value)
            for key, value in dict(state["merge_to_submission"]).items()  # type: ignore[arg-type]
        }
        return engine

    def _record(self, submission_id: str) -> _SubmissionRecord:
        try:
            return self._records[submission_id]
        except KeyError as exc:
            raise ApprovalError("unknown_submission", submission_id) from exc

    def submit(self, request: SubmissionRequest) -> Submission:
        head_sha = _require_sha(request.head_sha, "head_sha")
        base_sha = _require_sha(request.base_sha, "base_sha")
        target_sha = _require_sha(request.target_sha, "target_sha")
        if not all(
            (
                request.organization_id,
                request.repository_id,
                request.task_id,
                request.target_branch,
                request.policy_version,
            )
        ):
            raise ApprovalError("invalid_submission", "submission identifiers may not be empty")
        existing = self.submission_for_task(
            request.organization_id,
            request.repository_id,
            request.task_id,
        )
        if existing is not None:
            raise ApprovalError(
                "revision_required",
                "an existing task lineage must be revised instead of submitted again",
            )
        trusted_context = _trusted_context(request.trusted_context)
        risk_tier, reason = classify_risk(
            _risk_paths(request.paths, trusted_context, request.task_id),
            self._high_risk_patterns,
        )
        now = self._now()
        submission_id = self._next_id("submission")
        nonce = self._nonce_source()
        if not isinstance(nonce, bytes) or len(nonce) < 16:
            raise ApprovalError("invalid_nonce", "nonce source must return at least 16 bytes")
        submission = Submission(
            submission_id=submission_id,
            lineage_id=submission_id,
            organization_id=request.organization_id,
            repository_id=request.repository_id,
            task_id=request.task_id,
            proposer=request.proposer,
            head_sha=head_sha,
            base_sha=base_sha,
            target_branch=request.target_branch,
            target_sha=target_sha,
            policy_version=request.policy_version,
            paths=tuple(request.paths),
            risk_tier=risk_tier,
            risk_reason=reason,
            evidence=request.evidence,
            code_actors=tuple(
                {
                    actor.principal_id: actor for actor in (request.proposer, *request.code_actors)
                }.values()
            ),
            review_round=1,
            accepted_at=now,
            reverts_merge_id=request.reverts_merge_id,
            trusted_context=trusted_context,
        )
        if "goal_contract_sha256" in dict(submission.trusted_context) and any(
            not actor.vendor for actor in submission.code_actors
        ):
            raise ApprovalError(
                "vendor_provenance_required",
                "every code actor needs a service-verified vendor for autonomous merge",
            )
        record = _SubmissionRecord(
            snapshots=[submission],
            state=SubmissionState.SUBMITTED,
            nonce=nonce,
            nonce_commitment=hashlib.sha256(nonce).hexdigest(),
            cohort_id=self._next_id("cohort"),
            current_target_sha=target_sha,
        )
        self._records[submission_id] = record
        if (
            "goal_contract_sha256" in dict(submission.trusted_context)
            and risk_tier is RiskTier.SECURITY_GOVERNANCE
        ):
            self._terminalize_human_escalation(record, ("security_or_legal",))
        elif not request.evidence.pre_review_valid:
            record.state = SubmissionState.REJECTED_FOR_REVISION
        else:
            self._start_review_round(record)
        return submission

    def revise(
        self,
        submission_id: str,
        *,
        acting: AgentIdentity,
        head_sha: str,
        base_sha: str | None = None,
        target_sha: str | None = None,
        paths: Sequence[str] | None = None,
        evidence: EvidenceStatus | None = None,
        trusted_context: tuple[tuple[str, str], ...] | None = None,
    ) -> Submission:
        record = self._record(submission_id)
        current = record.submission
        if (
            record.state is SubmissionState.HUMAN_ESCALATION_REQUIRED
            or record.human_escalation_reasons
        ):
            raise ApprovalError(
                "human_escalation_required",
                "terminal human escalation requires a new human-resolved task lineage",
            )
        if (
            not _related(acting, current.proposer)
            or acting.principal_id != current.proposer.principal_id
        ):
            raise ApprovalError("not_proposer", "only the persistent proposer may revise")
        new_head = _require_sha(head_sha, "head_sha")
        new_base = _require_sha(base_sha or current.base_sha, "base_sha")
        new_target = _require_sha(target_sha or record.current_target_sha, "target_sha")
        new_paths = tuple(paths) if paths is not None else current.paths
        new_context = (
            _trusted_context(trusted_context)
            if trusted_context is not None
            else current.trusted_context
        )
        if (
            new_head,
            new_base,
            new_target,
            new_paths,
            new_context,
        ) == (
            current.head_sha,
            current.base_sha,
            record.current_target_sha,
            current.paths,
            current.trusted_context,
        ):
            raise ApprovalError(
                "unchanged_revision",
                "a revision requires a new head, target, paths, or trusted goal binding",
            )
        risk_tier, reason = classify_risk(
            _risk_paths(new_paths, new_context, current.task_id),
            self._high_risk_patterns,
        )
        snapshot = replace(
            current,
            head_sha=new_head,
            base_sha=new_base,
            target_sha=new_target,
            paths=new_paths,
            risk_tier=risk_tier,
            risk_reason=reason,
            evidence=evidence or current.evidence,
            trusted_context=new_context,
            review_round=current.review_round + 1,
            accepted_at=self._now(),
        )
        if "goal_contract_sha256" in dict(snapshot.trusted_context) and any(
            not actor.vendor for actor in snapshot.code_actors
        ):
            raise ApprovalError(
                "vendor_provenance_required",
                "every code actor needs a service-verified vendor for autonomous merge",
            )
        record.snapshots.append(snapshot)
        record.current_target_sha = new_target
        record.state = SubmissionState.SUBMITTED
        record.current_assignments.clear()
        record.effective_reviews.clear()
        record.rejected_reviews.clear()
        record.dismissed_findings.clear()
        record.disputed_findings.clear()
        record.counterevidence_hash = ""
        record.counterevidence = ()
        record.adjudication_assignment_id = None
        record.adjudication = None
        record.integration_assignment_id = None
        record.integration_attestation = None
        record.authorization = None
        record.authorization_used = False
        record.monitor_assignment_id = None
        record.monitor_attestation = None
        record.rollback_assignment_id = None
        record.revert_submission_id = None
        if (
            "goal_contract_sha256" in dict(snapshot.trusted_context)
            and risk_tier is RiskTier.SECURITY_GOVERNANCE
        ):
            self._terminalize_human_escalation(record, ("security_or_legal",))
        elif not snapshot.evidence.pre_review_valid:
            record.state = SubmissionState.REJECTED_FOR_REVISION
        else:
            self._start_review_round(record)
        return snapshot

    def submission(self, submission_id: str) -> Submission:
        return self._record(submission_id).submission

    def submission_for_task(
        self,
        organization_id: str,
        repository_id: str,
        task_id: str,
    ) -> Submission | None:
        """Return the one durable lineage for an exact governed task."""

        matches = [
            record.submission
            for record in self._records.values()
            if (
                record.submission.organization_id,
                record.submission.repository_id,
                record.submission.task_id,
            )
            == (organization_id, repository_id, task_id)
        ]
        if len(matches) > 1:
            raise ApprovalError(
                "invalid_state",
                "multiple submission lineages exist for the same governed task",
            )
        return matches[0] if matches else None

    def history(self, submission_id: str) -> tuple[Submission, ...]:
        return tuple(self._record(submission_id).snapshots)

    def state(self, submission_id: str) -> SubmissionState:
        return self._record(submission_id).state

    def human_escalation_reasons(self, submission_id: str) -> tuple[str, ...]:
        return tuple(sorted(self._record(submission_id).human_escalation_reasons))

    def current_target_sha(self, submission_id: str) -> str:
        return self._record(submission_id).current_target_sha

    def merge_record(self, submission_id: str) -> MergeRecord | None:
        """Return the immutable governed merge subject, when one exists."""

        return self._record(submission_id).merge

    def assignments(
        self, submission_id: str, *, current_only: bool = False
    ) -> tuple[Assignment, ...]:
        record = self._record(submission_id)
        if current_only:
            ids = set(record.current_assignments.values())
            ids.update(
                assignment_id
                for assignment_id in (
                    record.adjudication_assignment_id,
                    record.integration_assignment_id,
                    record.monitor_assignment_id,
                    record.rollback_assignment_id,
                )
                if assignment_id
            )
            return tuple(record.assignments[item] for item in record.assignments if item in ids)
        return tuple(record.assignments.values())

    def bind_assignment_credential(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        credential_id: str,
    ) -> Assignment:
        """Replace a live assignment's polling credential with a scoped one.

        The broad worker credential may discover and accept an assignment but
        may not attest to it.  Acceptance obtains a distinct credential from
        the service issuer, then this transition binds the immutable
        assignment identity to that credential.  All existing attestation
        paths continue through ``_assert_actor`` and therefore record and
        require the scoped credential without a bypass.
        """

        record = self._record(submission_id)
        try:
            assignment = record.assignments[assignment_id]
        except KeyError as exc:
            raise ApprovalError("unknown_assignment", assignment_id) from exc
        self._assert_constitutional_actor(assignment, acting)
        if not credential_id.strip():
            raise ApprovalError("invalid_identity", "scoped credential ID may not be empty")
        if credential_id == assignment.identity.credential_id:
            raise ApprovalError(
                "credential_not_scoped", "assignment credential must differ from polling credential"
            )
        if assignment_id in record.terminal_assignments:
            raise ApprovalError(
                "assignment_terminal", "terminal assignment cannot rotate credential"
            )
        if (
            assignment.review_round != record.submission.review_round
            or assignment.head_sha != record.submission.head_sha
        ):
            raise ApprovalError("stale_assignment", "assignment is not current")
        if self._now() > assignment.expires_at:
            raise ApprovalError("assignment_expired", assignment_id)
        # The service has authenticated ``acting`` against a live coordination
        # session.  Binding therefore refreshes both live fields instead of
        # retaining the session snapshot captured when the worker was selected.
        scoped_identity = replace(acting, credential_id=credential_id)
        scoped_assignment = replace(assignment, identity=scoped_identity)
        record.assignments[assignment_id] = scoped_assignment
        return scoped_assignment

    def assignment_work_stage(self, submission_id: str, assignment_id: str) -> str | None:
        """Project remaining work separately from the sealed decision history."""

        record = self._record(submission_id)
        current = {item.assignment_id for item in self.assignments(submission_id, current_only=True)}
        if assignment_id not in current:
            return None
        assignment = record.assignments[assignment_id]
        if (
            self._now() >= assignment.expires_at
            or assignment.review_round != record.submission.review_round
            or assignment.head_sha != record.submission.head_sha
            or record.human_escalation_reasons
            or record.state in {
                SubmissionState.HUMAN_ESCALATION_REQUIRED,
                SubmissionState.SUPERSEDED,
                SubmissionState.CLOSED,
                SubmissionState.REVERTED,
            }
        ):
            return None
        if assignment_id not in record.terminal_assignments:
            return "evaluate"
        try:
            self.merge_resume_authorization(submission_id, assignment_id)
        except ApprovalError:
            return None
        return "record_merge"

    def merge_resume_authorization(
        self, submission_id: str, assignment_id: str,
    ) -> MergeAuthorization:
        """Read an existing live merge tail; never renew or issue authority."""

        record = self._record(submission_id)
        authorization = record.authorization
        if (
            record.state is not SubmissionState.MERGE_AUTHORIZED
            or authorization is None
            or assignment_id != record.integration_assignment_id
            or assignment_id not in record.terminal_assignments
            or record.merge is not None
        ):
            raise ApprovalError("assignment_terminal", "no authorized merge work remains")
        return self.preflight_merge(
            submission_id, authorization.authorization_id, assignment_id,
            acting=record.assignments[assignment_id].identity,
            observed_head_sha=record.submission.head_sha,
            observed_target_sha=record.current_target_sha,
            prospective_merge_sha=authorization.prospective_merge_sha,
        )

    def _assert_credential_work(self, submission_id: str, assignment_id: str) -> None:
        if self.assignment_work_stage(submission_id, assignment_id) is None:
            raise ApprovalError("assignment_terminal", "assignment has no live remaining work")

    def replace_assignment_credential(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        previous_credential_id: str,
        credential_id: str,
    ) -> Assignment:
        """Replace one lost scoped credential without changing assignment authority.

        Recovery is initiated with the worker's polling identity.  The backend
        separately bounds the number of recoveries and revokes the old token;
        this transition only proves that the exact live assignment is being
        rebound to the same persistent worker and scope.
        """

        record = self._record(submission_id)
        try:
            assignment = record.assignments[assignment_id]
        except KeyError as exc:
            raise ApprovalError("unknown_assignment", assignment_id) from exc
        expected = assignment.identity
        if not _same_constitutional_identity(acting, expected) or (
            acting.session_id != expected.session_id
        ):
            raise ApprovalError(
                "assignment_identity_mismatch",
                "credential recovery is not bound to the assigned worker",
            )
        if acting.credential_id == previous_credential_id:
            raise ApprovalError(
                "credential_not_scoped",
                "credential recovery must be authorized by the polling credential",
            )
        if expected.credential_id != previous_credential_id:
            raise ApprovalError(
                "credential_binding_conflict",
                "the assignment is no longer bound to the credential being replaced",
            )
        if not credential_id.strip() or credential_id in {
            acting.credential_id,
            previous_credential_id,
        }:
            raise ApprovalError(
                "credential_not_scoped",
                "replacement credential must be distinct from polling and prior credentials",
            )
        self._assert_credential_work(submission_id, assignment_id)
        if (
            assignment.review_round != record.submission.review_round
            or assignment.head_sha != record.submission.head_sha
        ):
            raise ApprovalError("stale_assignment", "assignment is not current")
        if self._now() > assignment.expires_at:
            raise ApprovalError("assignment_expired", assignment_id)
        scoped = replace(assignment, identity=replace(expected, credential_id=credential_id))
        record.assignments[assignment_id] = scoped
        return scoped

    def rebind_assignment_credential(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        previous_credential_id: str,
        credential_id: str,
    ) -> Assignment:
        """Move accepted assignment authority to a restarted live session.

        The persistent worker, role, cohort, immutable input and assignment ID
        do not change.  Only the authenticated session and its scoped
        credential rotate.  The composite backend validates that the old
        session is no longer live and atomically revokes the prior credential
        alongside this transition.
        """

        record = self._record(submission_id)
        try:
            assignment = record.assignments[assignment_id]
        except KeyError as exc:
            raise ApprovalError("unknown_assignment", assignment_id) from exc
        expected = assignment.identity
        if not _same_constitutional_identity(acting, expected):
            raise ApprovalError(
                "assignment_identity_mismatch",
                "session rebind changed the assignment's constitutional worker",
            )
        if acting.session_id == expected.session_id:
            raise ApprovalError(
                "assignment_session_unchanged",
                "session rebind requires a distinct authenticated session",
            )
        if expected.credential_id != previous_credential_id:
            raise ApprovalError(
                "credential_binding_conflict",
                "the assignment is no longer bound to the credential being rebound",
            )
        if not credential_id.strip() or credential_id in {
            acting.credential_id,
            previous_credential_id,
        }:
            raise ApprovalError(
                "credential_not_scoped",
                "rebound credential must be distinct from polling and prior credentials",
            )
        self._assert_credential_work(submission_id, assignment_id)
        if (
            assignment.review_round != record.submission.review_round
            or assignment.head_sha != record.submission.head_sha
        ):
            raise ApprovalError("stale_assignment", "assignment is not current")
        if self._now() > assignment.expires_at:
            raise ApprovalError("assignment_expired", assignment_id)
        rebound = replace(
            assignment,
            identity=replace(acting, credential_id=credential_id),
        )
        record.assignments[assignment_id] = rebound
        return rebound

    def selection_audit(self, submission_id: str) -> tuple[SelectionAudit, ...]:
        return tuple(self._record(submission_id).selection_audits)

    @staticmethod
    def _review_roles(tier: RiskTier) -> tuple[Role, ...]:
        if tier is RiskTier.SECURITY_GOVERNANCE:
            return (Role.CORRECTNESS, Role.SECURITY)
        return (Role.CORRECTNESS,)

    def _eligible(self, record: _SubmissionRecord, role: Role) -> list[WorkerRegistration]:
        submission = record.submission
        goal_mode = "goal_contract_sha256" in dict(submission.trusted_context)
        code_actor_vendors = {actor.vendor for actor in submission.code_actors if actor.vendor}
        result: list[WorkerRegistration] = []
        for worker in self._workers.values():
            identity = worker.identity
            if not worker.available or role not in worker.roles:
                continue
            if worker.repository_ids and submission.repository_id not in worker.repository_ids:
                continue
            if not worker.model_family_verified or not identity.model_family:
                continue
            if (
                self._allowed_model_families
                and identity.model_family not in self._allowed_model_families
            ):
                continue
            if any(_related(identity, actor) for actor in submission.code_actors):
                continue
            if goal_mode and role in self._review_roles(submission.risk_tier) and (
                not identity.vendor or identity.vendor in code_actor_vendors
            ):
                continue
            result.append(worker)
        return sorted(result, key=lambda worker: worker.worker_id)

    def _selection_score(self, record: _SubmissionRecord, label: str) -> bytes:
        submission = record.submission
        message = "\0".join((record.cohort_id, submission.policy_version, label)).encode()
        return hmac.new(self._selection_secret, record.nonce + message, hashlib.sha256).digest()

    def _audit_selection(
        self,
        record: _SubmissionRecord,
        role: Role,
        purpose: AssignmentPurpose,
        eligible: Sequence[WorkerRegistration],
        selected: WorkerRegistration,
        reason: str,
    ) -> None:
        record.selection_audits.append(
            SelectionAudit(
                submission_id=record.submission.submission_id,
                review_round=record.submission.review_round,
                role=role,
                purpose=purpose,
                cohort_id=record.cohort_id,
                nonce_commitment=record.nonce_commitment,
                eligibility_set_hash=_canonical_hash([worker.worker_id for worker in eligible]),
                selected_worker_id=selected.worker_id,
                reason=reason,
                selected_at=self._now(),
            )
        )

    def _review_combination_valid(
        self,
        record: _SubmissionRecord,
        workers: Sequence[WorkerRegistration],
    ) -> bool:
        identities = [worker.identity for worker in workers]
        require_models = record.submission.risk_tier is RiskTier.SECURITY_GOVERNANCE
        return all(
            self._independent_of(a, b, require_model_diversity=require_models)
            for index, a in enumerate(identities)
            for b in identities[index + 1 :]
        )

    def _choose_review_slots(self, record: _SubmissionRecord) -> bool:
        roles = self._review_roles(record.submission.risk_tier)
        candidates: dict[Role, list[WorkerRegistration]] = {}
        for role in roles:
            fixed = record.slot_workers.get(role)
            if fixed:
                worker = self._workers.get(fixed)
                if (
                    worker is None
                    or role not in worker.roles
                    or worker not in self._eligible(record, role)
                ):
                    return False
                candidates[role] = [worker]
            else:
                candidates[role] = self._eligible(record, role)
            if not candidates[role]:
                return False
        combinations = [
            combo
            for combo in product(*(candidates[role] for role in roles))
            if self._review_combination_valid(record, combo)
        ]
        if not combinations:
            return False
        chosen = min(
            combinations,
            key=lambda combo: self._selection_score(
                record,
                "primary-cohort:" + ":".join(worker.worker_id for worker in combo),
            ),
        )
        for role, worker in zip(roles, chosen, strict=True):
            if role not in record.slot_workers:
                record.slot_workers[role] = worker.worker_id
                self._audit_selection(
                    record,
                    role,
                    AssignmentPurpose.PRIMARY_REVIEW,
                    candidates[role],
                    worker,
                    "initial_service_selection",
                )
        return True

    def _new_assignment(
        self,
        record: _SubmissionRecord,
        worker: WorkerRegistration,
        role: Role,
        purpose: AssignmentPurpose,
    ) -> Assignment:
        submission = record.submission
        now = self._now()
        assignment_id = self._next_id("assignment")
        bundle = self._assignment_input_bundle(
            record,
            assignment_id=assignment_id,
            worker_id=worker.worker_id,
            role=role,
            purpose=purpose,
            review_round=submission.review_round,
            target_sha=record.current_target_sha,
        )
        assignment = Assignment(
            assignment_id=assignment_id,
            submission_id=submission.submission_id,
            review_round=submission.review_round,
            role=role,
            purpose=purpose,
            worker_id=worker.worker_id,
            identity=worker.identity,
            head_sha=submission.head_sha,
            base_sha=submission.base_sha,
            target_branch=submission.target_branch,
            target_sha=record.current_target_sha,
            policy_version=submission.policy_version,
            cohort_id=record.cohort_id,
            input_bundle_hash=_canonical_hash(bundle),
            issued_at=now,
            expires_at=now + self._assignment_ttl,
        )
        record.assignments[assignment.assignment_id] = assignment
        record.assignment_bundles[assignment.assignment_id] = json.loads(
            json.dumps(bundle, allow_nan=False, sort_keys=True)
        )
        return assignment

    @staticmethod
    def _review_input(record: _SubmissionRecord) -> list[dict[str, object]]:
        review_ids = set(record.effective_reviews.values()) | set(record.rejected_reviews.values())
        reviews = [
            record.review_attestations[attestation_id]
            for attestation_id in review_ids
            if attestation_id in record.review_attestations
        ]
        return [
            {
                "attestation_id": review.attestation_id,
                "role": review.role.value,
                "reviewer_principal_id": review.reviewer.principal_id,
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
                "integrity_hash": review.integrity_hash,
                "goal_sha256": review.goal_sha256,
                "reviewed_sha": review.reviewed_sha,
                "goal_acknowledgement_verdict": review.goal_acknowledgement_verdict,
                "reviewer_vendor": review.reviewer_vendor,
                "required_ci_sha256": review.required_ci_sha256,
                "policy_commit": review.policy_commit,
                "policy_hash": review.policy_hash,
                "reviewer_system_policy_version": review.reviewer_system_policy_version,
                "reviewer_system_policy_sha256": review.reviewer_system_policy_sha256,
            }
            for review in sorted(
                reviews,
                key=lambda item: (item.role.value, item.attestation_id),
            )
        ]

    @staticmethod
    def _workflow_input(record: _SubmissionRecord, purpose: AssignmentPurpose) -> dict[str, object]:
        workflow: dict[str, object] = {"purpose": purpose.value}
        if purpose in {
            AssignmentPurpose.ADJUDICATION,
            AssignmentPurpose.REPLACEMENT_REVIEW,
            AssignmentPurpose.INTEGRATION,
        }:
            workflow["reviews"] = ApprovalEngine._review_input(record)
        if purpose is AssignmentPurpose.ADJUDICATION:
            workflow["dispute"] = {
                "finding_ids": sorted(record.disputed_findings),
                "counterevidence_sha256": record.counterevidence_hash,
                "counterevidence": list(record.counterevidence),
            }
        if (
            purpose
            in {
                AssignmentPurpose.REPLACEMENT_REVIEW,
                AssignmentPurpose.INTEGRATION,
            }
            and record.adjudication is not None
        ):
            workflow["adjudication"] = {
                "attestation_id": record.adjudication.attestation_id,
                "decisions": [
                    [finding_id, decision.value]
                    for finding_id, decision in record.adjudication.decisions
                ],
                "counterevidence_sha256": record.adjudication.counterevidence_hash,
                "integrity_hash": record.adjudication.integrity_hash,
            }
        if purpose in {AssignmentPurpose.MONITOR, AssignmentPurpose.ROLLBACK}:
            merge = record.merge
            if merge is None:
                raise ApprovalError(
                    "invalid_state", "post-merge assignment has no immutable merge subject"
                )
            workflow["merge"] = {
                "merge_id": merge.merge_id,
                "head_sha": merge.head_sha,
                "previous_target_sha": merge.previous_target_sha,
                "merge_commit_sha": merge.merge_commit_sha,
                "authorization_id": merge.authorization_id,
            }
        if purpose is AssignmentPurpose.ROLLBACK:
            monitor = record.monitor_attestation
            if monitor is None:
                raise ApprovalError(
                    "invalid_state", "rollback assignment has no monitor attestation"
                )
            workflow["monitor"] = {
                "attestation_id": monitor.attestation_id,
                "signal": monitor.signal.value,
                "evidence": list(monitor.evidence),
                "integrity_hash": monitor.integrity_hash,
            }
        return workflow

    @staticmethod
    def _assignment_input_bundle(
        record: _SubmissionRecord,
        *,
        assignment_id: str,
        worker_id: str,
        role: Role,
        purpose: AssignmentPurpose,
        review_round: int,
        target_sha: str,
    ) -> dict[str, object]:
        try:
            submission = next(
                item for item in record.snapshots if item.review_round == review_round
            )
        except StopIteration as exc:
            raise ApprovalError(
                "invalid_state", "assignment review round has no submission snapshot"
            ) from exc
        context = dict(submission.trusted_context)
        raw_evidence = context.get("verification_evidence_json", "{}")
        try:
            verification_evidence = json.loads(raw_evidence)
        except (TypeError, ValueError) as exc:
            raise ApprovalError(
                "invalid_state", "trusted verification evidence is not canonical JSON"
            ) from exc
        return {
            "schema_version": "1",
            "assignment": {
                "assignment_id": assignment_id,
                "submission_id": submission.submission_id,
                "lineage_id": submission.lineage_id,
                "review_round": review_round,
                "worker_id": worker_id,
                "role": role.value,
                "purpose": purpose.value,
                "cohort_id": record.cohort_id,
            },
            "task": {
                "organization_id": submission.organization_id,
                "repository_id": submission.repository_id,
                "task_id": submission.task_id,
                "submission_kind": context.get("submission_kind", "implementation"),
            },
            "checkout": {
                "target_branch": submission.target_branch,
                "base_sha": submission.base_sha,
                "head_sha": submission.head_sha,
                "target_sha": target_sha,
            },
            "diff": {
                "changed_paths": list(submission.paths),
                "path_count": len(submission.paths),
                "risk_tier": submission.risk_tier.value,
                "risk_reason": submission.risk_reason,
            },
            "policy": {
                "version": submission.policy_version,
                "commit": context.get("policy_commit"),
                "hash": context.get("policy_hash"),
            },
            "coordination": {
                "claim_id": context.get("claim_id"),
                "handoff_id": context.get("handoff_id"),
                "fencing_token": context.get("fencing_token"),
                "handoff_summary_sha256": context.get("handoff_summary_sha256"),
            },
            "deterministic_verification": {
                "evidence_sha256": context.get("verification_evidence_sha256"),
                "evidence": verification_evidence,
            },
            "acceptance_criteria": {
                "sha256": context.get("acceptance_criteria_sha256"),
                "value": json.loads(context.get("acceptance_criteria_json", "null")),
            },
            "goal_contract": {
                "sha256": context.get("goal_contract_sha256"),
                "value": json.loads(context.get("goal_contract_json", "null")),
                "writer_acknowledgement": json.loads(
                    context.get("writer_goal_acknowledgement_json", "null")
                ),
                "pull_request": {
                    "number": context.get("pull_request_number"),
                    "node_id": context.get("pull_request_node_id"),
                },
            },
            "required_ci": {
                "sha256": context.get("required_ci_sha256"),
                "required": json.loads(context.get("required_ci_json", "null")),
                "successful": json.loads(context.get("successful_ci_json", "null")),
            },
            "escalation_reasons": json.loads(
                context.get("escalation_reasons_json", "[]")
            ),
            "reviewer_system_policy": {
                "version": context.get("reviewer_system_policy_version"),
                "sha256": context.get("reviewer_system_policy_sha256"),
            },
            "workflow": ApprovalEngine._workflow_input(record, purpose),
        }

    def assignment_input_bundle(self, submission_id: str, assignment_id: str) -> dict[str, object]:
        """Return the exact content-hashed, data-minimized worker input."""

        record = self._record(submission_id)
        try:
            assignment = record.assignments[assignment_id]
        except KeyError as exc:
            raise ApprovalError("unknown_assignment", assignment_id) from exc
        try:
            bundle = record.assignment_bundles[assignment_id]
        except KeyError as exc:
            raise ApprovalError(
                "input_bundle_integrity_failure",
                "persisted assignment has no immutable input bundle",
            ) from exc
        if _canonical_hash(bundle) != assignment.input_bundle_hash:
            raise ApprovalError(
                "input_bundle_integrity_failure",
                "persisted assignment input does not match its content hash",
            )
        return json.loads(json.dumps(bundle, sort_keys=True))

    def review_attestations(
        self, submission_id: str, *, current_only: bool = True
    ) -> tuple[ReviewAttestation, ...]:
        """Return immutable review records for status and adjudication clients."""

        record = self._record(submission_id)
        reviews = tuple(record.review_attestations.values())
        if current_only:
            reviews = tuple(
                review for review in reviews if review.head_sha == record.submission.head_sha
            )
        return tuple(sorted(reviews, key=lambda item: item.attestation_id))

    def _start_review_round(self, record: _SubmissionRecord) -> None:
        if not self._choose_review_slots(record):
            record.state = SubmissionState.BLOCKED_CAPACITY
            return
        for role in self._review_roles(record.submission.risk_tier):
            worker = self._workers[record.slot_workers[role]]
            assignment = self._new_assignment(
                record, worker, role, AssignmentPurpose.PRIMARY_REVIEW
            )
            record.current_assignments[role] = assignment.assignment_id
        record.state = SubmissionState.REVIEWING

    @staticmethod
    def _assert_constitutional_actor(assignment: Assignment, acting: AgentIdentity) -> None:
        if not _same_constitutional_identity(acting, assignment.identity):
            raise ApprovalError(
                "assignment_identity_mismatch",
                "acting identity is not the assignment's constitutional worker",
            )

    @staticmethod
    def _assert_actor(assignment: Assignment, acting: AgentIdentity) -> None:
        expected = assignment.identity
        if (
            not _same_constitutional_identity(acting, expected)
            or acting.session_id != expected.session_id
            or acting.credential_id != expected.credential_id
        ):
            raise ApprovalError(
                "assignment_identity_mismatch", "acting identity is not assignment-bound"
            )

    def _assert_live_assignment(
        self,
        record: _SubmissionRecord,
        assignment_id: str,
        acting: AgentIdentity,
        purposes: frozenset[AssignmentPurpose],
    ) -> Assignment:
        try:
            assignment = record.assignments[assignment_id]
        except KeyError as exc:
            raise ApprovalError("unknown_assignment", assignment_id) from exc
        self._assert_actor(assignment, acting)
        if assignment.purpose not in purposes:
            raise ApprovalError(
                "role_separation", f"{assignment.purpose.value} cannot perform this action"
            )
        if assignment_id in record.terminal_assignments:
            raise ApprovalError("assignment_terminal", "only one terminal attestation is accepted")
        if (
            assignment.review_round != record.submission.review_round
            or assignment.head_sha != record.submission.head_sha
        ):
            raise ApprovalError(
                "stale_assignment", "assignment is not bound to the current immutable SHA"
            )
        if self._now() > assignment.expires_at:
            raise ApprovalError("assignment_expired", assignment_id)
        return assignment

    def record_review(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        head_sha: str,
        verdict: Verdict,
        findings: Sequence[ReviewFinding] = (),
        checks: Sequence[str] = (),
        evidence: Sequence[str] = (),
        limitations: Sequence[str] = (),
        request_id: str,
        goal_sha256: str | None = None,
        reviewed_candidate_sha: str | None = None,
        goal_acknowledgement_verdict: str | None = None,
        required_ci_sha256: str | None = None,
        policy_commit: str | None = None,
        policy_hash: str | None = None,
        reviewer_system_policy_version: str | None = None,
        reviewer_system_policy_sha256: str | None = None,
    ) -> ReviewAttestation:
        record = self._record(submission_id)
        assignment = self._assert_live_assignment(
            record,
            assignment_id,
            acting,
            frozenset((AssignmentPurpose.PRIMARY_REVIEW, AssignmentPurpose.REPLACEMENT_REVIEW)),
        )
        reviewed_sha = _require_sha(head_sha, "head_sha")
        if reviewed_sha != assignment.head_sha:
            raise ApprovalError("stale_approval", "review does not attest to the assigned head SHA")
        findings_tuple = tuple(findings)
        if verdict is Verdict.REJECT and not any(item.blocking for item in findings_tuple):
            raise ApprovalError(
                "rejection_without_blocker", "a rejection requires an actionable blocker"
            )
        if verdict is Verdict.APPROVE and any(item.blocking for item in findings_tuple):
            raise ApprovalError(
                "approval_with_blocker", "an approval cannot contain a blocking finding"
            )
        if not request_id:
            raise ApprovalError("missing_request_id", "mutations require an idempotency request ID")
        context_goal = dict(record.submission.trusted_context).get("goal_contract_sha256")
        if context_goal is not None:
            if limitations:
                self._terminalize_human_escalation(record, ("ambiguous_goal",))
                raise ApprovalError(
                    "human_escalation_required",
                    "a limited goal review requires terminal human escalation",
                )
            if goal_sha256 != context_goal:
                raise ApprovalError(
                    "goal_acknowledgement_mismatch", "review did not bind the canonical goal"
                )
            if required_ci_sha256 != dict(record.submission.trusted_context).get(
                "required_ci_sha256"
            ):
                raise ApprovalError(
                    "required_ci_mismatch", "review did not bind the required CI set"
                )
            if (
                policy_commit
                != dict(record.submission.trusted_context).get("policy_commit")
                or policy_hash
                != dict(record.submission.trusted_context).get("policy_hash")
            ):
                raise ApprovalError(
                    "policy_binding_mismatch",
                    "review did not bind the exact protected policy bytes",
                )
            if (
                reviewer_system_policy_version
                != dict(record.submission.trusted_context).get(
                    "reviewer_system_policy_version"
                )
                or reviewer_system_policy_sha256
                != dict(record.submission.trusted_context).get(
                    "reviewer_system_policy_sha256"
                )
                or reviewer_system_policy_version != REVIEWER_SYSTEM_POLICY_VERSION
                or reviewer_system_policy_sha256 != REVIEWER_SYSTEM_POLICY_SHA256
            ):
                raise ApprovalError(
                    "reviewer_policy_binding_mismatch",
                    "review did not bind the immutable reviewer system policy",
                )
            if reviewed_candidate_sha != record.submission.head_sha:
                raise ApprovalError("stale_approval", "REVIEWED-SHA differs from candidate SHA")
            expected_goal_verdict = (
                "PASS" if verdict is Verdict.APPROVE else "NEEDS_CHANGES"
            )
            if goal_acknowledgement_verdict != expected_goal_verdict:
                raise ApprovalError(
                    "goal_acknowledgement_mismatch",
                    "structured goal verdict differs from the review verdict",
                )
            code_actor_vendors = {
                actor.vendor for actor in record.submission.code_actors if actor.vendor
            }
            if not acting.vendor or acting.vendor in code_actor_vendors:
                raise ApprovalError(
                    "cross_vendor_review_required",
                    "autonomous merge requires another verified vendor",
                )
        now = self._now()
        content = {
            "submission": submission_id,
            "assignment": assignment_id,
            "reviewer": acting.principal_id,
            "role": assignment.role.value,
            "head": reviewed_sha,
            "base": assignment.base_sha,
            "target": assignment.target_sha,
            "verdict": verdict.value,
            "findings": [(item.finding_id, item.summary, item.blocking) for item in findings_tuple],
            "checks": list(checks),
            "evidence": list(evidence),
            "limitations": list(limitations),
            "request": request_id,
            "goal_sha256": goal_sha256,
            "reviewed_sha": reviewed_candidate_sha,
            "goal_acknowledgement_verdict": goal_acknowledgement_verdict,
            "reviewer_vendor": acting.vendor or None,
            "required_ci_sha256": required_ci_sha256,
            "policy_commit": policy_commit,
            "policy_hash": policy_hash,
            "reviewer_system_policy_version": reviewer_system_policy_version,
            "reviewer_system_policy_sha256": reviewer_system_policy_sha256,
        }
        submission = record.submission
        attestation = ReviewAttestation(
            attestation_id=self._next_id("review"),
            organization_id=submission.organization_id,
            repository_id=submission.repository_id,
            task_id=submission.task_id,
            submission_id=submission_id,
            policy_version=submission.policy_version,
            reviewer=acting,
            role=assignment.role,
            head_sha=reviewed_sha,
            base_sha=assignment.base_sha,
            target_branch=assignment.target_branch,
            target_sha=assignment.target_sha,
            checks=tuple(checks),
            evidence=tuple(evidence),
            verdict=verdict,
            findings=findings_tuple,
            limitations=tuple(limitations),
            timestamp=now,
            expires_at=now + self._attestation_ttl,
            request_id=request_id,
            integrity_hash=self._integrity_tag(content),
            goal_sha256=goal_sha256,
            reviewed_sha=reviewed_candidate_sha,
            goal_acknowledgement_verdict=goal_acknowledgement_verdict,
            reviewer_vendor=acting.vendor or None,
            required_ci_sha256=required_ci_sha256,
            policy_commit=policy_commit,
            policy_hash=policy_hash,
            reviewer_system_policy_version=reviewer_system_policy_version,
            reviewer_system_policy_sha256=reviewer_system_policy_sha256,
        )
        record.review_attestations[attestation.attestation_id] = attestation
        record.terminal_assignments.add(assignment_id)
        if verdict is Verdict.APPROVE:
            record.effective_reviews[assignment.role] = attestation.attestation_id
        else:
            record.rejected_reviews[assignment.role] = attestation.attestation_id
        if assignment.purpose is AssignmentPurpose.REPLACEMENT_REVIEW:
            if verdict is Verdict.REJECT:
                record.state = SubmissionState.BLOCKED_QUORUM
            else:
                self._evaluate_review_quorum(record)
        else:
            self._evaluate_primary_reviews(record)
        return attestation

    def require_human_escalation(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        reasons: Sequence[str],
    ) -> tuple[str, ...]:
        """Terminally stop agent authority when a reviewer raises an exception."""

        record = self._record(submission_id)
        self._assert_live_assignment(
            record,
            assignment_id,
            acting,
            frozenset(
                (AssignmentPurpose.PRIMARY_REVIEW, AssignmentPurpose.REPLACEMENT_REVIEW)
            ),
        )
        normalized = tuple(sorted(set(reasons)))
        if (
            not normalized
            or len(normalized) != len(tuple(reasons))
            or any(reason not in ESCALATION_REASONS for reason in normalized)
        ):
            raise ApprovalError(
                "invalid_escalation_reason", "review escalation reasons are malformed"
            )
        if "goal_contract_sha256" not in dict(record.submission.trusted_context):
            raise ApprovalError(
                "goal_contract_required", "legacy review cannot create autonomous escalation"
            )
        self._terminalize_human_escalation(record, normalized)
        return tuple(sorted(record.human_escalation_reasons))

    @staticmethod
    def _terminalize_human_escalation(
        record: _SubmissionRecord, reasons: Sequence[str]
    ) -> None:
        record.human_escalation_reasons.update(reasons)
        record.terminal_assignments.update(record.assignments)
        record.current_assignments.clear()
        record.adjudication_assignment_id = None
        record.integration_assignment_id = None
        record.monitor_assignment_id = None
        record.rollback_assignment_id = None
        record.authorization = None
        record.authorization_used = False
        record.state = SubmissionState.HUMAN_ESCALATION_REQUIRED

    def _evaluate_primary_reviews(self, record: _SubmissionRecord) -> None:
        assignment_ids = [
            record.current_assignments[role]
            for role in self._review_roles(record.submission.risk_tier)
        ]
        if not all(item in record.terminal_assignments for item in assignment_ids):
            record.state = SubmissionState.REVIEWING
            return
        if record.rejected_reviews:
            record.state = SubmissionState.REJECTED_FOR_REVISION
            return
        self._evaluate_review_quorum(record)

    def _effective_review_objects(self, record: _SubmissionRecord) -> list[ReviewAttestation]:
        return [
            record.review_attestations[record.effective_reviews[role]]
            for role in self._review_roles(record.submission.risk_tier)
            if role in record.effective_reviews
        ]

    def _evaluate_review_quorum(self, record: _SubmissionRecord) -> None:
        roles = self._review_roles(record.submission.risk_tier)
        if not all(role in record.effective_reviews for role in roles):
            # Every caller guarantees a complete effective-review set; entering
            # REPLACEMENT_REVIEWING here would wedge because no replacement
            # assignment is issued on this path.
            raise ApprovalError(
                "invalid_state", "review quorum evaluated without a complete review set"
            )
        reviews = self._effective_review_objects(record)
        if any(review.head_sha != record.submission.head_sha for review in reviews):
            raise ApprovalError("stale_approval", "quorum contains an approval for another SHA")
        require_models = record.submission.risk_tier is RiskTier.SECURITY_GOVERNANCE
        if not all(
            self._independent_of(a.reviewer, b.reviewer, require_model_diversity=require_models)
            for index, a in enumerate(reviews)
            for b in reviews[index + 1 :]
        ):
            record.state = SubmissionState.BLOCKED_QUORUM
            return
        record.state = SubmissionState.QUORUM_SATISFIED
        self._assign_integration(record)

    def request_adjudication(
        self,
        submission_id: str,
        *,
        acting: AgentIdentity,
        disputed_finding_ids: Iterable[str],
        counterevidence: Sequence[str],
    ) -> Assignment | None:
        record = self._record(submission_id)
        submission = record.submission
        if acting.principal_id != submission.proposer.principal_id or not _related(
            acting, submission.proposer
        ):
            raise ApprovalError("not_proposer", "only the persistent proposer may dispute blockers")
        if record.state is not SubmissionState.REJECTED_FOR_REVISION:
            raise ApprovalError("adjudication_not_available", record.state.value)
        if "goal_contract_sha256" in dict(submission.trusted_context):
            self._terminalize_human_escalation(record, ("agent_disagreement",))
            return None
        round_number = submission.review_round
        if round_number in record.adjudication_used_rounds:
            raise ApprovalError(
                "adjudication_already_used", "exactly one adjudication is allowed per SHA round"
            )
        primary_ids = [
            record.current_assignments[role] for role in self._review_roles(submission.risk_tier)
        ]
        if not all(item in record.terminal_assignments for item in primary_ids):
            raise ApprovalError(
                "reviews_pending", "all primary reviews must finish before adjudication"
            )
        all_blockers = {
            finding.finding_id
            for attestation_id in record.rejected_reviews.values()
            for finding in record.review_attestations[attestation_id].findings
            if finding.blocking
        }
        disputed = set(disputed_finding_ids)
        if not disputed or not disputed <= all_blockers:
            raise ApprovalError("invalid_dispute", "disputed findings must name recorded blockers")
        excluded = [submission.proposer]
        excluded.extend(review.reviewer for review in record.review_attestations.values())
        candidates = [
            worker
            for worker in self._eligible(record, Role.ADJUDICATOR)
            if all(self._independent_of(worker.identity, identity) for identity in excluded)
        ]
        if not candidates:
            record.state = SubmissionState.BLOCKED_CAPACITY
            raise ApprovalError("no_adjudicator", "no fresh independent adjudicator is available")
        selected = min(
            candidates,
            key=lambda worker: self._selection_score(record, f"adjudicator:{worker.worker_id}"),
        )
        self._audit_selection(
            record,
            Role.ADJUDICATOR,
            AssignmentPurpose.ADJUDICATION,
            candidates,
            selected,
            "one_time_dispute_adjudication",
        )
        record.adjudication_used_rounds.add(round_number)
        record.disputed_findings = disputed
        record.counterevidence_hash = _canonical_hash(list(counterevidence))
        record.counterevidence = tuple(counterevidence)
        assignment = self._new_assignment(
            record, selected, Role.ADJUDICATOR, AssignmentPurpose.ADJUDICATION
        )
        record.adjudication_assignment_id = assignment.assignment_id
        record.state = SubmissionState.ADJUDICATION_PENDING
        return assignment

    def record_adjudication(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        head_sha: str,
        decisions: Mapping[str, AdjudicationDecision],
        request_id: str,
    ) -> AdjudicationAttestation:
        record = self._record(submission_id)
        assignment = self._assert_live_assignment(
            record, assignment_id, acting, frozenset((AssignmentPurpose.ADJUDICATION,))
        )
        reviewed_sha = _require_sha(head_sha, "head_sha")
        if reviewed_sha != assignment.head_sha:
            raise ApprovalError("stale_adjudication", "adjudication is bound to another SHA")
        if set(decisions) != record.disputed_findings:
            raise ApprovalError(
                "incomplete_adjudication", "every named disputed blocker needs a decision"
            )
        if not request_id:
            raise ApprovalError("missing_request_id", "mutations require an idempotency request ID")
        ordered = tuple(sorted(decisions.items()))
        now = self._now()
        content = {
            "submission": submission_id,
            "assignment": assignment_id,
            "head": reviewed_sha,
            "adjudicator": acting.principal_id,
            "decisions": [(key, value.value) for key, value in ordered],
            "counterevidence": record.counterevidence_hash,
            "request": request_id,
        }
        attestation = AdjudicationAttestation(
            attestation_id=self._next_id("adjudication"),
            submission_id=submission_id,
            head_sha=reviewed_sha,
            adjudicator=acting,
            decisions=ordered,
            counterevidence_hash=record.counterevidence_hash,
            timestamp=now,
            request_id=request_id,
            integrity_hash=self._integrity_tag(content),
        )
        record.adjudication = attestation
        record.terminal_assignments.add(assignment_id)
        all_blockers = {
            finding.finding_id
            for attestation_id in record.rejected_reviews.values()
            for finding in record.review_attestations[attestation_id].findings
            if finding.blocking
        }
        dismissed = {
            finding_id
            for finding_id, decision in ordered
            if decision is AdjudicationDecision.DISMISS
        }
        record.dismissed_findings.update(dismissed)
        if (
            any(decision is AdjudicationDecision.SUSTAIN for decision in decisions.values())
            or not all_blockers <= dismissed
        ):
            record.state = SubmissionState.BLOCKED_QUORUM
            return attestation
        self._assign_replacement_reviews(record)
        return attestation

    def _historical_review_identities(self, record: _SubmissionRecord) -> list[AgentIdentity]:
        identities = [review.reviewer for review in record.review_attestations.values()]
        if record.adjudication:
            identities.append(record.adjudication.adjudicator)
        return identities

    def _assign_replacement_reviews(self, record: _SubmissionRecord) -> None:
        rejected_roles = tuple(record.rejected_reviews)
        fixed_reviews = [
            review
            for role, attestation_id in record.effective_reviews.items()
            if role not in rejected_roles
            for review in (record.review_attestations[attestation_id],)
        ]
        excluded = self._historical_review_identities(record)
        candidate_sets: dict[Role, list[WorkerRegistration]] = {}
        for role in rejected_roles:
            candidate_sets[role] = [
                worker
                for worker in self._eligible(record, role)
                if all(self._independent_of(worker.identity, identity) for identity in excluded)
            ]
            if not candidate_sets[role]:
                record.state = SubmissionState.BLOCKED_QUORUM
                return
        combinations = []
        require_models = record.submission.risk_tier is RiskTier.SECURITY_GOVERNANCE
        for combo in product(*(candidate_sets[role] for role in rejected_roles)):
            identities = [review.reviewer for review in fixed_reviews] + [
                worker.identity for worker in combo
            ]
            if all(
                self._independent_of(a, b, require_model_diversity=require_models)
                for index, a in enumerate(identities)
                for b in identities[index + 1 :]
            ):
                combinations.append(combo)
        if not combinations:
            record.state = SubmissionState.BLOCKED_QUORUM
            return
        chosen = min(
            combinations,
            key=lambda combo: self._selection_score(
                record,
                "replacement:" + ":".join(worker.worker_id for worker in combo),
            ),
        )
        for role, worker in zip(rejected_roles, chosen, strict=True):
            record.slot_workers[role] = worker.worker_id
            self._audit_selection(
                record,
                role,
                AssignmentPurpose.REPLACEMENT_REVIEW,
                candidate_sets[role],
                worker,
                "post_adjudication_single_replacement",
            )
            assignment = self._new_assignment(
                record, worker, role, AssignmentPurpose.REPLACEMENT_REVIEW
            )
            record.current_assignments[role] = assignment.assignment_id
            record.effective_reviews.pop(role, None)
        record.state = SubmissionState.REPLACEMENT_REVIEWING

    def record_capacity_failure(self, submission_id: str, assignment_id: str) -> Assignment | None:
        """Record controller timeout/failure without converting a verdict into capacity."""
        record = self._record(submission_id)
        try:
            assignment = record.assignments[assignment_id]
        except KeyError as exc:
            raise ApprovalError("unknown_assignment", assignment_id) from exc
        if assignment_id in record.terminal_assignments:
            raise ApprovalError(
                "verdict_not_capacity", "recorded verdicts cannot be erased by reassignment"
            )
        if assignment.review_round != record.submission.review_round:
            raise ApprovalError("stale_assignment", assignment_id)
        record.terminal_assignments.add(assignment_id)
        if assignment.purpose in (
            AssignmentPurpose.REPLACEMENT_REVIEW,
            AssignmentPurpose.ADJUDICATION,
        ):
            record.state = (
                SubmissionState.BLOCKED_QUORUM
                if assignment.purpose is AssignmentPurpose.REPLACEMENT_REVIEW
                else SubmissionState.BLOCKED_CAPACITY
            )
            return None
        key = f"{assignment.purpose.value}:{assignment.role.value}"
        if record.capacity_reassignments.get(key, 0) >= 1:
            record.state = SubmissionState.BLOCKED_CAPACITY
            return None
        excluded_ids = {
            prior.worker_id
            for prior in record.assignments.values()
            if prior.purpose is assignment.purpose and prior.role is assignment.role
        }
        excluded_identities = [
            prior.identity
            for prior in record.assignments.values()
            if prior.assignment_id != assignment_id
            and prior.review_round == record.submission.review_round
            and prior.purpose
            in (
                AssignmentPurpose.PRIMARY_REVIEW,
                AssignmentPurpose.REPLACEMENT_REVIEW,
                AssignmentPurpose.INTEGRATION,
            )
        ]
        candidates = [
            worker
            for worker in self._eligible(record, assignment.role)
            if worker.worker_id not in excluded_ids
            and all(
                self._independent_of(
                    worker.identity,
                    identity,
                    require_model_diversity=(
                        record.submission.risk_tier is RiskTier.SECURITY_GOVERNANCE
                        and assignment.role in (Role.CORRECTNESS, Role.SECURITY)
                    ),
                )
                for identity in excluded_identities
            )
        ]
        if not candidates:
            record.state = SubmissionState.BLOCKED_CAPACITY
            return None
        selected = min(
            candidates,
            key=lambda worker: self._selection_score(record, f"capacity:{key}:{worker.worker_id}"),
        )
        record.capacity_reassignments[key] = 1
        self._audit_selection(
            record,
            assignment.role,
            assignment.purpose,
            candidates,
            selected,
            "single_capacity_reassignment",
        )
        if assignment.purpose is AssignmentPurpose.PRIMARY_REVIEW:
            record.slot_workers[assignment.role] = selected.worker_id
            replacement = self._new_assignment(
                record, selected, assignment.role, AssignmentPurpose.PRIMARY_REVIEW
            )
            record.current_assignments[assignment.role] = replacement.assignment_id
            record.state = SubmissionState.REVIEWING
            return replacement
        if assignment.purpose is AssignmentPurpose.INTEGRATION:
            record.integration_worker_id = selected.worker_id
            replacement = self._new_assignment(
                record, selected, Role.INTEGRATION, AssignmentPurpose.INTEGRATION
            )
            record.integration_assignment_id = replacement.assignment_id
            record.state = SubmissionState.INTEGRATION_PENDING
            return replacement
        record.state = SubmissionState.BLOCKED_CAPACITY
        return None

    def reconcile_expired_assignments(
        self, submission_id: str
    ) -> tuple[CapacityReconciliation, ...]:
        """Apply bounded capacity handling to expired current assignments.

        This operation is safe to call repeatedly: terminal and superseded
        assignments are ignored, preventing polling from resampling workers.
        """

        record = self._record(submission_id)
        now = self._now()
        current_ids = set(record.current_assignments.values())
        current_ids.update(
            assignment_id
            for assignment_id in (
                record.adjudication_assignment_id,
                record.integration_assignment_id,
                record.monitor_assignment_id,
                record.rollback_assignment_id,
            )
            if assignment_id
        )
        reconciled: list[CapacityReconciliation] = []
        for assignment_id in sorted(current_ids):
            assignment = record.assignments[assignment_id]
            if assignment_id in record.terminal_assignments or now <= assignment.expires_at:
                continue
            try:
                replacement = self.record_capacity_failure(submission_id, assignment_id)
            except ApprovalError as exc:
                if exc.code in {"verdict_not_capacity", "stale_assignment"}:
                    continue
                raise
            reconciled.append(
                CapacityReconciliation(
                    expired_assignment=assignment,
                    replacement_assignment=replacement,
                    resulting_state=record.state,
                )
            )
        return tuple(reconciled)

    def _select_special_worker(
        self,
        record: _SubmissionRecord,
        role: Role,
        purpose: AssignmentPurpose,
        *,
        sticky_worker_id: str | None,
        reason: str,
        extra_excluded: Sequence[AgentIdentity] = (),
    ) -> WorkerRegistration | None:
        if sticky_worker_id:
            return self._workers.get(sticky_worker_id)
        excluded = [
            record.submission.proposer,
            *self._historical_review_identities(record),
            *extra_excluded,
        ]
        candidates = [
            worker
            for worker in self._eligible(record, role)
            if all(self._independent_of(worker.identity, identity) for identity in excluded)
        ]
        if not candidates:
            return None
        selected = min(
            candidates,
            key=lambda worker: self._selection_score(record, f"{purpose.value}:{worker.worker_id}"),
        )
        self._audit_selection(record, role, purpose, candidates, selected, reason)
        return selected

    def _assign_integration(self, record: _SubmissionRecord) -> None:
        if "goal_contract_sha256" in dict(record.submission.trusted_context):
            # A cross-vendor PASS reviewer may execute the already-governed
            # integration stage.  Requiring a third independent vendor would
            # deadlock the intended Codex/Claude two-vendor topology.  This is
            # a fresh, narrowly scoped assignment; the terminal review
            # credential is never reused.
            reviews = self._effective_review_objects(record)
            if not reviews:
                record.state = SubmissionState.BLOCKED_CAPACITY
                return
            review = min(reviews, key=lambda item: item.attestation_id)
            worker = next(
                (
                    candidate
                    for candidate in self._workers.values()
                    if _same_constitutional_identity(candidate.identity, review.reviewer)
                    and candidate.available
                ),
                None,
            )
            if worker is None:
                record.state = SubmissionState.BLOCKED_CAPACITY
                return
            record.integration_worker_id = worker.worker_id
            assignment = self._new_assignment(
                record,
                worker,
                review.role,
                AssignmentPurpose.INTEGRATION,
            )
            record.integration_assignment_id = assignment.assignment_id
            record.state = SubmissionState.INTEGRATION_PENDING
            return
        worker = self._select_special_worker(
            record,
            Role.INTEGRATION,
            AssignmentPurpose.INTEGRATION,
            sticky_worker_id=record.integration_worker_id,
            reason="quorum_triggered_integration_selection",
        )
        if worker is None:
            record.state = SubmissionState.BLOCKED_CAPACITY
            return
        record.integration_worker_id = worker.worker_id
        assignment = self._new_assignment(
            record, worker, Role.INTEGRATION, AssignmentPurpose.INTEGRATION
        )
        record.integration_assignment_id = assignment.assignment_id
        record.state = SubmissionState.INTEGRATION_PENDING

    def record_integration(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        head_sha: str,
        target_sha: str,
        prospective_merge_sha: str,
        approved: bool,
        checks: Sequence[str],
        evidence: Sequence[str],
        worker_verification: WorkerVerification | None,
        request_id: str,
    ) -> IntegrationAttestation:
        record = self._record(submission_id)
        self._assert_live_assignment(
            record, assignment_id, acting, frozenset((AssignmentPurpose.INTEGRATION,))
        )
        head = _require_sha(head_sha, "head_sha")
        target = _require_sha(target_sha, "target_sha")
        prospective = _require_sha(prospective_merge_sha, "prospective_merge_sha")
        if head != record.submission.head_sha or target != record.current_target_sha:
            raise ApprovalError("stale_integration", "integration evidence is not current")
        if not approved:
            record.terminal_assignments.add(assignment_id)
            record.state = SubmissionState.REJECTED_FOR_REVISION
            raise ApprovalError(
                "integration_rejected", "semantic conflict requires a new proposer revision"
            )
        if not checks or not evidence or not request_id:
            raise ApprovalError(
                "missing_integration_evidence",
                "integration approval requires checks, evidence, and request ID",
            )
        if not isinstance(worker_verification, WorkerVerification):
            raise ApprovalError(
                "missing_worker_verification",
                "integration approval requires isolated worker verification",
            )
        if worker_verification.commit_sha != prospective:
            raise ApprovalError(
                "worker_verification_mismatch",
                "worker verification is not bound to the prospective merge",
            )
        if worker_verification.exit_code != 0 or worker_verification.timed_out:
            raise ApprovalError(
                "worker_verification_failed",
                "isolated worker verification did not complete successfully",
            )
        now = self._now()
        content = {
            "submission": submission_id,
            "assignment": assignment_id,
            "integrator": acting.principal_id,
            "head": head,
            "target": target,
            "prospective": prospective,
            "checks": list(checks),
            "evidence": list(evidence),
            "worker_verification": _encode_state(worker_verification),
            "request": request_id,
            "goal_sha256": dict(record.submission.trusted_context).get(
                "goal_contract_sha256"
            ),
            "required_ci_sha256": dict(record.submission.trusted_context).get(
                "required_ci_sha256"
            ),
            "policy_commit": dict(record.submission.trusted_context).get("policy_commit"),
            "policy_hash": dict(record.submission.trusted_context).get("policy_hash"),
            "reviewer_system_policy_version": dict(record.submission.trusted_context).get(
                "reviewer_system_policy_version"
            ),
            "reviewer_system_policy_sha256": dict(record.submission.trusted_context).get(
                "reviewer_system_policy_sha256"
            ),
        }
        attestation = IntegrationAttestation(
            attestation_id=self._next_id("integration"),
            submission_id=submission_id,
            head_sha=head,
            target_sha=target,
            prospective_merge_sha=prospective,
            integrator=acting,
            checks=tuple(checks),
            evidence=tuple(evidence),
            worker_verification=worker_verification,
            timestamp=now,
            expires_at=now + self._attestation_ttl,
            request_id=request_id,
            integrity_hash=self._integrity_tag(content),
            goal_sha256=dict(record.submission.trusted_context).get("goal_contract_sha256"),
            required_ci_sha256=dict(record.submission.trusted_context).get("required_ci_sha256"),
            policy_commit=dict(record.submission.trusted_context).get("policy_commit"),
            policy_hash=dict(record.submission.trusted_context).get("policy_hash"),
            reviewer_system_policy_version=dict(record.submission.trusted_context).get(
                "reviewer_system_policy_version"
            ),
            reviewer_system_policy_sha256=dict(record.submission.trusted_context).get(
                "reviewer_system_policy_sha256"
            ),
        )
        record.integration_attestation = attestation
        record.terminal_assignments.add(assignment_id)
        record.state = SubmissionState.INTEGRATING
        return attestation

    def preflight_integration(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        head_sha: str,
        target_sha: str,
        prospective_merge_sha: str,
    ) -> Assignment:
        """Validate current integration authority before an external check stage."""

        record = self._record(submission_id)
        assignment = self._assert_live_assignment(
            record, assignment_id, acting, frozenset((AssignmentPurpose.INTEGRATION,))
        )
        head = _require_sha(head_sha, "head_sha")
        target = _require_sha(target_sha, "target_sha")
        _require_sha(prospective_merge_sha, "prospective_merge_sha")
        if head != record.submission.head_sha or target != record.current_target_sha:
            raise ApprovalError("stale_integration", "integration evidence is not current")
        self._assert_current_quorum(record)
        return assignment

    def _assert_current_quorum(self, record: _SubmissionRecord) -> None:
        if (
            record.state is SubmissionState.HUMAN_ESCALATION_REQUIRED
            or record.human_escalation_reasons
        ):
            raise ApprovalError(
                "human_escalation_required",
                "terminal human escalation cannot authorize an agent merge",
            )
        if not record.submission.evidence.merge_valid:
            raise ApprovalError(
                "deterministic_gate_failed", "non-review merge gates are not satisfied"
            )
        reviews = self._effective_review_objects(record)
        if len(reviews) != len(self._review_roles(record.submission.risk_tier)):
            raise ApprovalError("quorum_incomplete", "required review roles are incomplete")
        now = self._now()
        if any(
            review.head_sha != record.submission.head_sha or now >= review.expires_at
            for review in reviews
        ):
            raise ApprovalError("stale_approval", "review approval is stale or expired")
        goal_sha256 = dict(record.submission.trusted_context).get("goal_contract_sha256")
        if goal_sha256 is not None and any(
            review.goal_sha256 != goal_sha256
            or review.reviewed_sha != record.submission.head_sha
            or review.base_sha != record.submission.base_sha
            or review.target_sha != record.current_target_sha
            or review.goal_acknowledgement_verdict != "PASS"
            or review.required_ci_sha256
            != dict(record.submission.trusted_context).get("required_ci_sha256")
            or review.policy_commit
            != dict(record.submission.trusted_context).get("policy_commit")
            or review.policy_hash
            != dict(record.submission.trusted_context).get("policy_hash")
            or review.reviewer_system_policy_version
            != dict(record.submission.trusted_context).get(
                "reviewer_system_policy_version"
            )
            or review.reviewer_system_policy_sha256
            != dict(record.submission.trusted_context).get(
                "reviewer_system_policy_sha256"
            )
            or bool(review.limitations)
            or not review.reviewer_vendor
            or review.reviewer_vendor
            in {actor.vendor for actor in record.submission.code_actors if actor.vendor}
            for review in reviews
        ):
            raise ApprovalError(
                "goal_acknowledgement_mismatch",
                "review quorum is not bound to the current goal and candidate",
            )

    def authorize_merge(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        head_sha: str,
        target_sha: str,
        prospective_merge_sha: str,
    ) -> MergeAuthorization:
        record = self._record(submission_id)
        if assignment_id != record.integration_assignment_id:
            raise ApprovalError(
                "role_separation", "only the assigned integration agent can authorize"
            )
        assignment = record.assignments[assignment_id]
        self._assert_actor(assignment, acting)
        self._assert_current_quorum(record)
        attestation = record.integration_attestation
        if attestation is None:
            raise ApprovalError("integration_missing", "prospective merge has not been attested")
        head = _require_sha(head_sha, "head_sha")
        target = _require_sha(target_sha, "target_sha")
        prospective = _require_sha(prospective_merge_sha, "prospective_merge_sha")
        now = self._now()
        if now > attestation.expires_at:
            raise ApprovalError("integration_expired", "integration attestation expired")
        context = dict(record.submission.trusted_context)
        if "goal_contract_sha256" in context and (
            attestation.goal_sha256 != context.get("goal_contract_sha256")
            or attestation.required_ci_sha256 != context.get("required_ci_sha256")
            or attestation.policy_commit != context.get("policy_commit")
            or attestation.policy_hash != context.get("policy_hash")
            or attestation.reviewer_system_policy_version
            != context.get("reviewer_system_policy_version")
            or attestation.reviewer_system_policy_sha256
            != context.get("reviewer_system_policy_sha256")
        ):
            raise ApprovalError(
                "policy_binding_mismatch",
                "integration attestation is not bound to the current goal and policy",
            )
        if (head, target, prospective) != (
            record.submission.head_sha,
            record.current_target_sha,
            attestation.prospective_merge_sha,
        ):
            raise ApprovalError("merge_binding_mismatch", "authorization inputs are not exact")
        authorization = MergeAuthorization(
            authorization_id=self._next_id("merge-authorization"),
            submission_id=submission_id,
            head_sha=head,
            target_sha=target,
            prospective_merge_sha=prospective,
            integration_assignment_id=assignment_id,
            issued_at=now,
            expires_at=now + self._merge_authorization_ttl,
            goal_sha256=context.get("goal_contract_sha256"),
            required_ci_sha256=context.get("required_ci_sha256"),
            policy_commit=context.get("policy_commit"),
            policy_hash=context.get("policy_hash"),
            autonomous="goal_contract_sha256" in context,
            reviewer_system_policy_version=context.get("reviewer_system_policy_version"),
            reviewer_system_policy_sha256=context.get("reviewer_system_policy_sha256"),
        )
        record.authorization = authorization
        record.authorization_used = False
        record.state = SubmissionState.MERGE_AUTHORIZED
        return authorization

    def target_moved(self, submission_id: str, new_target_sha: str) -> Assignment | None:
        record = self._record(submission_id)
        if (
            record.state is SubmissionState.HUMAN_ESCALATION_REQUIRED
            or record.human_escalation_reasons
        ):
            raise ApprovalError(
                "human_escalation_required",
                "terminal human escalation cannot restart after a target move",
            )
        target = _require_sha(new_target_sha, "target_sha")
        if target == record.current_target_sha:
            raise ApprovalError("target_unchanged", target)
        record.current_target_sha = target
        record.integration_attestation = None
        record.authorization = None
        record.authorization_used = False
        if "goal_contract_sha256" in dict(record.submission.trusted_context):
            # The writer acknowledgement and every review attest the old
            # target SHA.  A target move therefore requires a new immutable
            # submission round (the head may stay unchanged) and a fresh
            # authenticated writer challenge before any reviewer is reissued.
            record.current_assignments.clear()
            record.effective_reviews.clear()
            record.rejected_reviews.clear()
            record.integration_assignment_id = None
            record.state = SubmissionState.REJECTED_FOR_REVISION
            return None
        if record.integration_worker_id is None:
            raise ApprovalError("integration_missing", "no sticky integration role slot exists")
        worker = self._workers[record.integration_worker_id]
        assignment = self._new_assignment(
            record, worker, Role.INTEGRATION, AssignmentPurpose.INTEGRATION
        )
        record.integration_assignment_id = assignment.assignment_id
        record.state = SubmissionState.INTEGRATION_PENDING
        return assignment

    def _assert_live_integration(self, record: _SubmissionRecord, assignment_id: str) -> None:
        """Credential recovery cannot extend a sealed integration's authority."""

        assignment = record.assignments[assignment_id]
        attestation = record.integration_attestation
        now = self._now()
        if now >= assignment.expires_at:
            raise ApprovalError("assignment_expired", assignment_id)
        if attestation is None:
            raise ApprovalError("integration_missing", "sealed integration is missing")
        if now >= attestation.expires_at:
            raise ApprovalError("integration_expired", "sealed integration expired")
        if (
            attestation.submission_id != assignment.submission_id
            or assignment_id != record.integration_assignment_id
            or attestation.head_sha != record.submission.head_sha
            or attestation.target_sha != record.current_target_sha
            or not _same_constitutional_identity(attestation.integrator, assignment.identity)
            or record.authorization is None
            or attestation.prospective_merge_sha != record.authorization.prospective_merge_sha
        ):
            raise ApprovalError("merge_binding_mismatch", "sealed integration is not current")
        for binding_field in (
            "goal_sha256", "required_ci_sha256", "policy_commit", "policy_hash",
            "reviewer_system_policy_version", "reviewer_system_policy_sha256",
        ):
            if getattr(attestation, binding_field) != getattr(record.authorization, binding_field):
                raise ApprovalError("policy_binding_mismatch", "sealed integration binding changed")

    def preflight_merge(
        self,
        submission_id: str,
        authorization_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        observed_head_sha: str,
        observed_target_sha: str,
        prospective_merge_sha: str,
    ) -> MergeAuthorization:
        """Validate exact merge authority without consuming or mutating it."""

        record = self._record(submission_id)
        authorization = record.authorization
        if authorization is None or authorization.authorization_id != authorization_id:
            raise ApprovalError("authorization_invalid", authorization_id)
        if record.authorization_used:
            raise ApprovalError("authorization_used", "merge authorization is single-use")
        if assignment_id != authorization.integration_assignment_id:
            raise ApprovalError(
                "role_separation", "only the attesting integration assignment may merge"
            )
        self._assert_actor(record.assignments[assignment_id], acting)
        if self._now() >= authorization.expires_at:
            raise ApprovalError("authorization_expired", authorization_id)
        self._assert_current_quorum(record)
        self._assert_live_integration(record, assignment_id)
        context = dict(record.submission.trusted_context)
        if authorization.autonomous and (
            authorization.goal_sha256 != context.get("goal_contract_sha256")
            or authorization.required_ci_sha256 != context.get("required_ci_sha256")
            or authorization.policy_commit != context.get("policy_commit")
            or authorization.policy_hash != context.get("policy_hash")
            or authorization.reviewer_system_policy_version
            != context.get("reviewer_system_policy_version")
            or authorization.reviewer_system_policy_sha256
            != context.get("reviewer_system_policy_sha256")
        ):
            raise ApprovalError(
                "authorization_invalid",
                "merge authorization is not bound to the current goal and policy",
            )
        head = _require_sha(observed_head_sha, "observed_head_sha")
        target = _require_sha(observed_target_sha, "observed_target_sha")
        prospective = _require_sha(prospective_merge_sha, "prospective_merge_sha")
        if (head, target, prospective) != (
            authorization.head_sha,
            authorization.target_sha,
            authorization.prospective_merge_sha,
        ):
            raise ApprovalError("merge_race", "head, target, or prospective merge moved")
        return authorization

    def record_merge(
        self,
        submission_id: str,
        authorization_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        observed_head_sha: str,
        observed_target_sha: str,
        merge_commit_sha: str,
    ) -> MergeRecord:
        record = self._record(submission_id)
        self._assert_current_quorum(record)
        authorization = record.authorization
        if authorization is None or authorization.authorization_id != authorization_id:
            raise ApprovalError("authorization_invalid", authorization_id)
        if record.authorization_used:
            raise ApprovalError("authorization_used", "merge authorization is single-use")
        if assignment_id != authorization.integration_assignment_id:
            raise ApprovalError(
                "role_separation", "only the attesting integration assignment may merge"
            )
        self._assert_actor(record.assignments[assignment_id], acting)
        now = self._now()
        if now >= authorization.expires_at:
            record.authorization = None
            raise ApprovalError("authorization_expired", authorization_id)
        self._assert_live_integration(record, assignment_id)
        context = dict(record.submission.trusted_context)
        if authorization.autonomous and (
            authorization.goal_sha256 != context.get("goal_contract_sha256")
            or authorization.required_ci_sha256 != context.get("required_ci_sha256")
            or authorization.policy_commit != context.get("policy_commit")
            or authorization.policy_hash != context.get("policy_hash")
            or authorization.reviewer_system_policy_version
            != context.get("reviewer_system_policy_version")
            or authorization.reviewer_system_policy_sha256
            != context.get("reviewer_system_policy_sha256")
        ):
            raise ApprovalError(
                "authorization_invalid",
                "merge authorization is not bound to the current goal and policy",
            )
        head = _require_sha(observed_head_sha, "observed_head_sha")
        target = _require_sha(observed_target_sha, "observed_target_sha")
        merge_sha = _require_sha(merge_commit_sha, "merge_commit_sha")
        if (head, target, merge_sha) != (
            authorization.head_sha,
            authorization.target_sha,
            authorization.prospective_merge_sha,
        ):
            record.authorization = None
            record.authorization_used = False
            record.integration_attestation = None
            if "goal_contract_sha256" in context:
                record.current_assignments.clear()
                record.effective_reviews.clear()
                record.rejected_reviews.clear()
                record.integration_assignment_id = None
                record.state = SubmissionState.REJECTED_FOR_REVISION
                raise ApprovalError(
                    "merge_race",
                    "merge subject moved; a fresh writer acknowledgement and review round are required",
                )
            # Re-arm the sticky integration slot exactly as target_moved does;
            # clearing state without a fresh assignment would wedge the
            # submission because the prior assignment is already terminal.
            if record.integration_worker_id is None:
                raise ApprovalError("integration_missing", "no sticky integration role slot exists")
            worker = self._workers[record.integration_worker_id]
            replacement = self._new_assignment(
                record, worker, Role.INTEGRATION, AssignmentPurpose.INTEGRATION
            )
            record.integration_assignment_id = replacement.assignment_id
            record.state = SubmissionState.INTEGRATION_PENDING
            raise ApprovalError(
                "merge_race",
                "head, target, or prospective merge moved; integration authority was reissued",
            )
        merge = MergeRecord(
            merge_id=self._next_id("merge"),
            submission_id=submission_id,
            head_sha=head,
            previous_target_sha=target,
            merge_commit_sha=merge_sha,
            authorization_id=authorization_id,
            merged_at=now,
        )
        record.authorization_used = True
        record.merge = merge
        # The protected target now names the exact recorded merge.  Preserve
        # the immutable submission base/target snapshot, but bind every
        # post-merge monitor and rollback assignment to the live Git target.
        record.current_target_sha = merge_sha
        record.state = SubmissionState.MERGED
        self._merge_to_submission[merge.merge_id] = submission_id
        self._assign_monitor(record)
        if record.submission.reverts_merge_id:
            original_id = self._merge_to_submission.get(record.submission.reverts_merge_id)
            if original_id:
                self._record(original_id).state = SubmissionState.REVERTED
        return merge

    def reconcile_observed_merge(
        self,
        submission_id: str,
        authorization_id: str,
        assignment_id: str,
        *,
        review_round: int,
        observed_head_sha: str,
        observed_target_sha: str,
        merge_commit_sha: str,
        merged_at: datetime,
    ) -> MergeRecord:
        """Record an already applied exact merge without reviving authority."""

        record = self._record(submission_id)
        head = _require_sha(observed_head_sha, "observed_head_sha")
        target = _require_sha(observed_target_sha, "observed_target_sha")
        merge_sha = _require_sha(merge_commit_sha, "merge_commit_sha")
        if merged_at.tzinfo is None or merged_at.utcoffset() is None:
            raise ApprovalError("invalid_clock", "observed merge time must be timezone-aware")
        merged_at = merged_at.astimezone(timezone.utc)
        existing = record.merge
        if existing is not None:
            if (
                existing.authorization_id == authorization_id
                and existing.head_sha == head
                and existing.previous_target_sha == target
                and existing.merge_commit_sha == merge_sha
            ):
                return existing
            raise ApprovalError(
                "historical_merge_conflict", "another governed merge is already recorded"
            )
        authorization = record.authorization
        assignment = record.assignments.get(assignment_id)
        if (
            record.state is not SubmissionState.MERGE_AUTHORIZED
            or record.authorization_used
            or record.integration_assignment_id != assignment_id
            or assignment is None
            or assignment.purpose is not AssignmentPurpose.INTEGRATION
            or record.submission.review_round != review_round
            or record.submission.head_sha != head
            or record.current_target_sha != target
            or (
                authorization is not None
                and (
                    authorization.authorization_id != authorization_id
                    or authorization.integration_assignment_id != assignment_id
                    or (
                        authorization.head_sha,
                        authorization.target_sha,
                        authorization.prospective_merge_sha,
                    )
                    != (head, target, merge_sha)
                )
            )
        ):
            raise ApprovalError(
                "historical_merge_conflict",
                "workflow advanced beyond the observed merge subject",
            )
        merge = MergeRecord(
            merge_id=self._next_id("merge"),
            submission_id=submission_id,
            head_sha=head,
            previous_target_sha=target,
            merge_commit_sha=merge_sha,
            authorization_id=authorization_id,
            merged_at=merged_at,
        )
        record.authorization_used = True
        record.merge = merge
        record.current_target_sha = merge_sha
        record.state = SubmissionState.MERGED
        self._merge_to_submission[merge.merge_id] = submission_id
        self._assign_monitor(record)
        if record.submission.reverts_merge_id:
            original_id = self._merge_to_submission.get(record.submission.reverts_merge_id)
            if original_id:
                self._record(original_id).state = SubmissionState.REVERTED
        return merge

    def _assign_monitor(self, record: _SubmissionRecord) -> None:
        worker = self._select_special_worker(
            record,
            Role.MONITOR,
            AssignmentPurpose.MONITOR,
            sticky_worker_id=record.monitor_worker_id,
            reason="successful_merge_monitor_selection",
            extra_excluded=(record.integration_attestation.integrator,)
            if record.integration_attestation
            else (),
        )
        if worker is None:
            record.state = SubmissionState.BLOCKED_CAPACITY
            return
        record.monitor_worker_id = worker.worker_id
        assignment = self._new_assignment(record, worker, Role.MONITOR, AssignmentPurpose.MONITOR)
        record.monitor_assignment_id = assignment.assignment_id
        record.state = SubmissionState.MONITORING

    def record_monitor_signal(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        signal: MonitorSignal,
        evidence: Sequence[str],
        request_id: str,
    ) -> MonitorAttestation:
        record = self._record(submission_id)
        self._assert_live_assignment(
            record, assignment_id, acting, frozenset((AssignmentPurpose.MONITOR,))
        )
        if record.merge is None:
            raise ApprovalError("merge_missing", "monitor has no merge subject")
        if not evidence or not request_id:
            raise ApprovalError(
                "monitor_evidence_missing", "monitor decisions require deterministic evidence"
            )
        now = self._now()
        content = {
            "merge": record.merge.merge_id,
            "monitor": acting.principal_id,
            "signal": signal.value,
            "evidence": list(evidence),
            "request": request_id,
        }
        attestation = MonitorAttestation(
            attestation_id=self._next_id("monitor"),
            merge_id=record.merge.merge_id,
            monitor=acting,
            signal=signal,
            evidence=tuple(evidence),
            timestamp=now,
            request_id=request_id,
            integrity_hash=self._integrity_tag(content),
        )
        record.monitor_attestation = attestation
        record.terminal_assignments.add(assignment_id)
        if signal.qualifies_for_rollback:
            self._terminalize_human_escalation(record, ("destructive_action",))
        else:
            record.state = SubmissionState.CLOSED
        return attestation

    def _assign_rollback(self, record: _SubmissionRecord) -> None:
        excluded = tuple(
            identity
            for identity in (
                record.monitor_attestation.monitor if record.monitor_attestation else None,
                record.integration_attestation.integrator
                if record.integration_attestation
                else None,
            )
            if identity is not None
        )
        worker = self._select_special_worker(
            record,
            Role.ROLLBACK,
            AssignmentPurpose.ROLLBACK,
            sticky_worker_id=record.rollback_worker_id,
            reason="qualifying_signal_rollback_selection",
            extra_excluded=excluded,
        )
        if worker is None:
            record.state = SubmissionState.BLOCKED_CAPACITY
            return
        record.rollback_worker_id = worker.worker_id
        assignment = self._new_assignment(record, worker, Role.ROLLBACK, AssignmentPurpose.ROLLBACK)
        record.rollback_assignment_id = assignment.assignment_id
        record.state = SubmissionState.ROLLBACK_PENDING

    def propose_revert(
        self,
        submission_id: str,
        assignment_id: str,
        *,
        acting: AgentIdentity,
        head_sha: str,
        base_sha: str,
        target_sha: str,
        paths: Sequence[str],
        evidence: EvidenceStatus,
        reason: str,
        trusted_context: tuple[tuple[str, str], ...] = (),
    ) -> Submission:
        del assignment_id, acting, head_sha, base_sha, target_sha, paths, evidence, reason
        del trusted_context
        record = self._record(submission_id)
        self._terminalize_human_escalation(record, ("destructive_action",))
        raise ApprovalError(
            "human_escalation_required",
            "a governed revert is destructive and requires explicit human resolution",
        )


_STATE_TYPES = {
    cls.__name__: cls
    for cls in (
        AgentIdentity,
        ConstitutionalIdentity,
        WorkerRegistration,
        EvidenceStatus,
        Submission,
        Assignment,
        SelectionAudit,
        ReviewFinding,
        ReviewAttestation,
        AdjudicationAttestation,
        IntegrationAttestation,
        WorkerVerification,
        MergeAuthorization,
        MergeRecord,
        MonitorAttestation,
        _SubmissionRecord,
    )
}
_STATE_ENUMS = {
    cls.__name__: cls
    for cls in (
        RiskTier,
        Role,
        Verdict,
        AdjudicationDecision,
        AssignmentPurpose,
        SubmissionState,
        MonitorSignal,
    )
}


def _encode_state(value: object) -> object:
    if is_dataclass(value):
        return {
            "__dataclass__": type(value).__name__,
            "fields": {
                item.name: _encode_state(getattr(value, item.name)) for item in fields(value)
            },
        }
    if isinstance(value, Enum):
        return {"__enum__": type(value).__name__, "value": value.value}
    if isinstance(value, datetime):
        return {"__datetime__": value.astimezone(timezone.utc).isoformat()}
    if isinstance(value, bytes):
        return {"__bytes__": value.hex()}
    if isinstance(value, tuple):
        return {"__tuple__": [_encode_state(item) for item in value]}
    if isinstance(value, (set, frozenset)):
        marker = "__frozenset__" if isinstance(value, frozenset) else "__set__"
        items = [_encode_state(item) for item in value]
        items.sort(key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")))
        return {marker: items}
    if isinstance(value, Mapping):
        return {
            "__mapping__": [
                [_encode_state(key), _encode_state(item)] for key, item in value.items()
            ]
        }
    if isinstance(value, list):
        return [_encode_state(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ApprovalError("invalid_state", f"cannot encode {type(value).__name__}")


def _decode_state(value: object) -> object:
    if isinstance(value, list):
        return [_decode_state(item) for item in value]
    if not isinstance(value, Mapping):
        return value
    if "__dataclass__" in value:
        type_name = str(value["__dataclass__"])
        try:
            state_type = _STATE_TYPES[type_name]
        except KeyError as exc:
            raise ApprovalError("invalid_state", f"unknown state type {type_name}") from exc
        raw_fields = value.get("fields")
        if not isinstance(raw_fields, Mapping):
            raise ApprovalError("invalid_state", "dataclass fields are malformed")
        return state_type(**{str(key): _decode_state(item) for key, item in raw_fields.items()})
    if "__enum__" in value:
        type_name = str(value["__enum__"])
        try:
            return _STATE_ENUMS[type_name](value["value"])
        except (KeyError, ValueError) as exc:
            raise ApprovalError("invalid_state", f"unknown enum {type_name}") from exc
    if "__datetime__" in value:
        return datetime.fromisoformat(str(value["__datetime__"]))
    if "__bytes__" in value:
        return bytes.fromhex(str(value["__bytes__"]))
    for marker, factory in (
        ("__tuple__", tuple),
        ("__frozenset__", frozenset),
        ("__set__", set),
    ):
        if marker in value:
            raw_items = value[marker]
            if not isinstance(raw_items, list):
                raise ApprovalError("invalid_state", f"{marker} is malformed")
            return factory(_decode_state(item) for item in raw_items)
    if "__mapping__" in value:
        raw_pairs = value["__mapping__"]
        if not isinstance(raw_pairs, list):
            raise ApprovalError("invalid_state", "mapping is malformed")
        return {
            _decode_state(pair[0]): _decode_state(pair[1])
            for pair in raw_pairs
            if isinstance(pair, list) and len(pair) == 2
        }
    raise ApprovalError("invalid_state", "unknown encoded state object")
