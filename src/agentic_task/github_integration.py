"""Trusted GitHub evidence, candidate construction and protected merges.

The integration app, rather than an agent request, derives submission paths,
constructs every candidate on an authorization-specific staging branch, and
advances the protected ref with an exact-before-OID compare-and-swap.
"""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import quote

from jsonschema import ValidationError

from agentic_task.claim_authority import (
    ClaimAuthorityError,
    canonical_claim_authority,
)
from agentic_task.goal_contract import (
    GoalContractError,
    canonical_goal,
    goal_digest,
    validate_escalations,
)
from agentic_task.schema import validate_task


_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_CANDIDATE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
_CHECK_NAME_RE = re.compile(r"[^\x00-\x1f\x7f]{1,100}\Z")
_CHECK_RUN_QUERY = "?filter=latest&per_page=100"
_COMPARE_QUERY = "?per_page=100&page=1"
_TRUSTED_CI_CONTROL_PREFIXES = (
    ".github/workflows/",
    ".github/scripts/",
)
_TASK_RECORD_MAX_BYTES = 256 * 1024
_TASK_MUTABLE_AFTER_CLAIM = frozenset(
    {"status", "completed_at", "updated_at", "branch", "pr"}
)
_TASK_MUTABLE_ON_CLAIM = frozenset(
    {
        "status",
        "updated_at",
        "claimed_by",
        "runtime",
        "claimed_at",
        "completed_at",
        "branch",
        "pr",
        "writer_goal_acknowledgement",
    }
)


class GitHubError(RuntimeError):
    """Stable, redacted Git-host failure safe to cross service boundaries."""

    def __init__(
        self,
        code: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.details = dict(details or {})


class GitHubTargetMoved(GitHubError):
    """Typed target-ref race carrying the trusted newly observed object ID."""

    def __init__(self, observed_target_sha: str) -> None:
        if not isinstance(observed_target_sha, str) or not _SHA_RE.fullmatch(
            observed_target_sha
        ):
            raise GitHubError("invalid_target_move_observation")
        self.observed_target_sha = observed_target_sha
        super().__init__(
            "target_moved",
            details={"observed_target_sha": observed_target_sha},
        )


class GitHubTransport(Protocol):
    """Narrow transport needed by :class:`GitHubIntegration`."""

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]: ...

    def compare_and_swap_protected_ref(
        self,
        *,
        before_sha: str,
        after_sha: str,
    ) -> str: ...

    def resolve_pull_request(
        self,
        *,
        head_sha: str,
        base_sha: str,
        target_branch: str,
    ) -> Mapping[str, Any]: ...

    def resolve_merged_pull_request(
        self,
        *,
        head_sha: str,
        target_branch: str,
        pull_request_number: int,
        pull_request_node_id: str,
        merge_commit_sha: str,
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class SubmissionVerificationSpec:
    """Immutable service inputs for GitHub-derived submission evidence."""

    repository: str
    target_branch: str
    base_sha: str
    head_sha: str
    target_sha: str
    required_checks: tuple[str, ...]
    task_id: str | None = None
    require_pull_request: bool = False
    claim_authority: Mapping[str, Any] | None = None
    submission_kind: str = "implementation"


@dataclass(frozen=True)
class VerifiedSubmission:
    """Minimized submission evidence derived by the integration identity."""

    base_sha: str
    head_sha: str
    target_sha: str
    paths: tuple[str, ...]
    checks: tuple[str, ...]
    evidence: tuple[str, ...]
    goal_contract: Mapping[str, Any] | None = None
    goal_sha256: str | None = None
    escalation_reasons: tuple[str, ...] = ()
    coordination_metadata_paths: tuple[str, ...] = ()
    pull_request_number: int | None = None
    pull_request_node_id: str | None = None
    claim_authority: Mapping[str, Any] | None = None
    submission_kind: str = "implementation"


@dataclass(frozen=True)
class MergeCandidateSpec:
    """Caller-independent inputs from protected service state."""

    candidate_id: str
    repository: str
    target_branch: str
    target_sha: str
    head_sha: str
    required_checks: tuple[str, ...]


@dataclass(frozen=True)
class StagedMergeCandidate:
    """GitHub-created candidate identity that the service must persist."""

    candidate_id: str
    repository: str
    target_branch: str
    target_sha: str
    head_sha: str
    prospective_merge_sha: str
    prospective_tree_sha: str
    staging_ref: str
    required_checks: tuple[str, ...]


@dataclass(frozen=True)
class HistoricalMergeSubject:
    """Immutable result subject selected from committed service state.

    It carries no execution permission, worker credential, current policy or
    requirement that staging refs and checks still exist.
    """

    repository: str
    repository_id: int
    repository_node_id: str
    target_branch: str
    head_sha: str
    target_sha: str
    merge_commit_sha: str
    merge_tree_sha: str
    pull_request_number: int
    pull_request_node_id: str

    def __post_init__(self) -> None:
        for name in ("repository_id", "pull_request_number"):
            if type(getattr(self, name)) is not int or not 0 < getattr(self, name) < 10**10:
                raise GitHubError("invalid_historical_merge_subject")
        for name in ("repository_node_id", "pull_request_node_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", value):
                raise GitHubError("invalid_historical_merge_subject")
        if not isinstance(self.repository, str) or not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", self.repository
        ):
            raise GitHubError("invalid_historical_merge_subject")
        if (
            not isinstance(self.target_branch, str)
            or not self.target_branch
            or len(self.target_branch) > 255
            or self.target_branch.startswith("/")
            or self.target_branch.endswith("/")
            or ".." in self.target_branch
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", self.target_branch)
        ):
            raise GitHubError("invalid_historical_merge_subject")
        for name in ("head_sha", "target_sha", "merge_commit_sha", "merge_tree_sha"):
            _require_sha(getattr(self, name), name)
        if len({self.head_sha, self.target_sha, self.merge_commit_sha}) != 3:
            raise GitHubError("invalid_historical_merge_subject")

    @property
    def sha256(self) -> str:
        encoded = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class HistoricalMergeObservation:
    """Exact historical GitHub result, not proof of its actor or current tip."""

    subject: HistoricalMergeSubject
    merged_at: str
    observed_at: str

    def __post_init__(self) -> None:
        if not isinstance(self.subject, HistoricalMergeSubject):
            raise GitHubError("invalid_historical_merge_subject")
        times = []
        for value in (self.merged_at, self.observed_at):
            if not isinstance(value, str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value
            ):
                raise GitHubError("invalid_merge_observation_time")
            try:
                times.append(datetime.fromisoformat(value.replace("Z", "+00:00")))
            except ValueError as exc:
                raise GitHubError("invalid_merge_observation_time") from exc
        if times[0] > times[1]:
            raise GitHubError("invalid_merge_observation_time")

    @property
    def subject_sha256(self) -> str:
        return self.subject.sha256


@dataclass(frozen=True)
class PostMergeSignalSpec:
    """Service-owned subject and claimed signal for live reconciliation."""

    merge_id: str
    repository: str
    target_branch: str
    previous_target_sha: str
    merge_commit_sha: str
    required_checks: tuple[str, ...]
    claimed_signal: str


@dataclass(frozen=True)
class VerifiedPostMergeSignal:
    """Minimized GitHub observation; agents cannot author its evidence."""

    merge_id: str
    repository: str
    target_branch: str
    previous_target_sha: str
    merge_commit_sha: str
    observed_target_sha: str
    signal: str
    checks: tuple[str, ...]
    evidence: tuple[str, ...]


# Transitional export for deployment adapters. This record is service-owned;
# it is never a request model and is not proof without live reconciliation.
MergeAuthorization = StagedMergeCandidate


def branch_protection_payload(
    *,
    integration_app_slug: str,
    integration_app_id: int,
    required_check_apps: Mapping[str, int],
    organization_owned: bool,
    governance_check: str = "agent-governance/quorum",
) -> dict[str, Any]:
    """Return the app-bound constitutional pilot branch protection."""

    if not organization_owned:
        raise ValueError(
            "app-only protected-branch restrictions require an organization-owned repository"
        )
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", integration_app_slug):
        raise ValueError("integration app slug is mandatory")
    integration_id = _positive_app_id(integration_app_id, "integration_app_id")
    normalized = _normalize_check_apps(required_check_apps)
    _valid_check_name(governance_check)
    if governance_check in normalized:
        raise ValueError("governance check is service-owned, not a CI check")

    checks = [
        {"context": name, "app_id": app_id}
        for name, app_id in sorted({**normalized, governance_check: integration_id}.items())
    ]
    return {
        "required_status_checks": {
            "strict": True,
            "contexts": [],
            "checks": checks,
        },
        "enforce_admins": True,
        "required_pull_request_reviews": None,
        "restrictions": {"users": [], "teams": [], "apps": [integration_app_slug]},
        "required_linear_history": False,
        "allow_force_pushes": False,
        "allow_deletions": False,
        "block_creations": True,
        "required_conversation_resolution": True,
        "lock_branch": False,
        "allow_fork_syncing": False,
    }


class GitHubIntegration:
    """Derive, construct, verify and merge exact service-owned GitHub state."""

    def __init__(
        self,
        transport: GitHubTransport,
        *,
        required_check_apps: Mapping[str, int],
        integration_app_id: int,
        governance_check: str = "agent-governance/quorum",
        isolated_verification_check: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._required_check_apps = _normalize_check_apps(required_check_apps)
        self._integration_app_id = _positive_app_id(integration_app_id, "integration_app_id")
        _valid_check_name(governance_check)
        if governance_check in self._required_check_apps:
            raise ValueError("governance check cannot be a pre-authorization CI check")
        if isolated_verification_check is not None:
            _valid_check_name(isolated_verification_check)
            if isolated_verification_check in {
                governance_check,
                *self._required_check_apps,
            }:
                raise ValueError("isolated verification check must have a distinct name")
        self._transport = transport
        self._governance_check = governance_check
        self._isolated_verification_check = isolated_verification_check
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _repository(value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
            raise GitHubError("invalid_repository")
        return value

    @staticmethod
    def _ref_segment(value: str) -> str:
        if not value or value.startswith("/") or value.endswith("/") or ".." in value:
            raise GitHubError("invalid_git_ref")
        return quote(value, safe="")

    @staticmethod
    def _staging_ref(candidate_id: str) -> str:
        if not _CANDIDATE_ID_RE.fullmatch(candidate_id):
            raise GitHubError("invalid_candidate_id")
        return f"refs/heads/agentic-integration/{candidate_id}"

    @staticmethod
    def _staging_branch(candidate_id: str) -> str:
        return GitHubIntegration._staging_ref(candidate_id).removeprefix("refs/heads/")

    def _validate_required_checks(self, required_checks: tuple[str, ...]) -> None:
        if (
            not isinstance(required_checks, tuple)
            or len(required_checks) != len(set(required_checks))
            or set(required_checks) != set(self._required_check_apps)
        ):
            raise GitHubError("required_check_policy_mismatch")

    def verify_submission(self, spec: SubmissionVerificationSpec) -> VerifiedSubmission:
        """Derive exact changed paths and deterministic checks from GitHub.

        The pilot requires a submission to be based on the still-current target.
        This closes both path-understatement and stale-base ambiguity. Compare
        responses at GitHub's 300-file ceiling are rejected as possibly truncated.
        """

        owner_repo = self._repository(spec.repository)
        self._ref_segment(spec.target_branch)
        _require_sha(spec.base_sha, "base_sha")
        _require_sha(spec.head_sha, "head_sha")
        _require_sha(spec.target_sha, "target_sha")
        self._validate_required_checks(spec.required_checks)
        if spec.submission_kind not in {"implementation", "task_proposal"}:
            raise GitHubError("invalid_submission_kind")
        if spec.base_sha != spec.target_sha:
            raise GitHubError("submission_base_target_mismatch")
        if spec.head_sha == spec.base_sha:
            raise GitHubError("submission_has_no_changes")
        observed_target = self._current_target(owner_repo, spec.target_branch)
        if observed_target != spec.target_sha:
            raise GitHubTargetMoved(observed_target)

        derived_paths = self._derive_changed_paths(
            owner_repo, base_sha=spec.base_sha, head_sha=spec.head_sha
        )
        check_apps = self._check_apps_for_paths(spec.required_checks, derived_paths)
        try:
            checks = self._verified_checks_for_sha(owner_repo, spec.head_sha, check_apps)
        except GitHubError as exc:
            self._raise_isolated_verification_error_if_needed(derived_paths, exc)
            raise
        check_evidence = tuple(
            f"github-check:{name}:app:{app_id}:success" for name, app_id in check_apps.items()
        )
        goal: Mapping[str, Any] | None = None
        goal_sha256: str | None = None
        escalation_reasons: tuple[str, ...] = ()
        coordination_metadata_paths: tuple[str, ...] = ()
        pull_request_number: int | None = None
        pull_request_node_id: str | None = None
        subject_evidence: tuple[str, ...] = ()
        if spec.task_id is not None:
            expected_task_path = f".agents/tasks/{spec.task_id}.json"
            if spec.submission_kind == "task_proposal":
                if derived_paths != (expected_task_path,):
                    raise GitHubError("task_proposal_mixed_changes")
                goal, goal_sha256, escalation_reasons = self._committed_task_proposal(
                    owner_repo,
                    task_id=spec.task_id,
                    head_sha=spec.head_sha,
                    base_sha=spec.base_sha,
                    claim_authority=spec.claim_authority,
                )
                coordination_metadata_paths = (expected_task_path,)
            else:
                goal, goal_sha256, escalation_reasons = self._committed_task_goal(
                    owner_repo,
                    task_id=spec.task_id,
                    head_sha=spec.head_sha,
                    base_sha=spec.base_sha,
                    claim_authority=spec.claim_authority,
                )
                task_paths = tuple(
                    path for path in derived_paths if path.startswith(".agents/tasks/")
                )
                if task_paths and task_paths != (expected_task_path,):
                    raise GitHubError("task_coordination_metadata_mismatch")
                if expected_task_path in derived_paths:
                    coordination_metadata_paths = (expected_task_path,)
        elif spec.submission_kind == "task_proposal":
            raise GitHubError("task_proposal_requires_task_id")
        if spec.require_pull_request:
            resolver = getattr(self._transport, "resolve_pull_request", None)
            if resolver is None:
                raise GitHubError("pull_request_verifier_unavailable")
            pull = resolver(
                head_sha=spec.head_sha,
                base_sha=spec.target_sha,
                target_branch=spec.target_branch,
            )
            if not isinstance(pull, Mapping):
                raise GitHubError("invalid_pull_request_subject")
            number = pull.get("number")
            node_id = pull.get("node_id")
            if (
                not isinstance(number, int)
                or isinstance(number, bool)
                or number <= 0
                or not isinstance(node_id, str)
                or not node_id
                or pull.get("head_sha") != spec.head_sha
                or pull.get("base_sha") != spec.target_sha
                or pull.get("target_branch") != spec.target_branch
                or pull.get("state") != "OPEN"
            ):
                raise GitHubError("invalid_pull_request_subject")
            pull_request_number = number
            pull_request_node_id = node_id
            subject_evidence = (f"github-pr:{number}:node:{node_id}",)
        return VerifiedSubmission(
            base_sha=spec.base_sha,
            head_sha=spec.head_sha,
            target_sha=spec.target_sha,
            paths=derived_paths,
            checks=tuple(checks),
            evidence=(
                f"github-compare:{spec.base_sha}...{spec.head_sha}",
                *check_evidence,
                *subject_evidence,
                *(
                    (f"service-claim:{spec.claim_authority['claim_id']}",)
                    if spec.claim_authority is not None
                    else ()
                ),
            ),
            goal_contract=goal,
            goal_sha256=goal_sha256,
            escalation_reasons=escalation_reasons,
            coordination_metadata_paths=coordination_metadata_paths,
            pull_request_number=pull_request_number,
            pull_request_node_id=pull_request_node_id,
            claim_authority=(
                canonical_claim_authority(spec.claim_authority)
                if spec.claim_authority is not None
                else None
            ),
            submission_kind=spec.submission_kind,
        )

    def _committed_task_proposal(
        self,
        owner_repo: str,
        *,
        task_id: str,
        head_sha: str,
        base_sha: str,
        claim_authority: Mapping[str, Any] | None,
    ) -> tuple[Mapping[str, Any], str, tuple[str, ...]]:
        """Validate a task-only proposal before it becomes protected-base authority."""

        if re.fullmatch(r"[0-9]{4}", task_id) is None:
            raise GitHubError("invalid_task_id")
        try:
            self._committed_task_record(owner_repo, task_id=task_id, ref=base_sha)
        except GitHubError as exc:
            if exc.code != "not_found":
                raise GitHubError("task_proposal_base_ambiguous") from exc
        else:
            raise GitHubError("task_proposal_already_exists")
        task = self._committed_task_record(owner_repo, task_id=task_id, ref=head_sha)
        forbidden = {
            "claimed_by",
            "runtime",
            "coordination_authority",
            "claimed_at",
            "completed_at",
            "branch",
            "pr",
            "writer_goal_acknowledgement",
        }
        if task.get("status") != "pending" or forbidden.intersection(task):
            raise GitHubError("invalid_task_proposal_lifecycle")
        goal = task.get("goal")
        raw_escalations = task.get("escalation_reasons", [])
        try:
            if not isinstance(goal, Mapping):
                raise GoalContractError("goal contract is missing")
            goal = canonical_goal(goal)
            if f".agents/tasks/{task_id}.json" not in goal["scope"]:
                raise GoalContractError("task proposal scope omits its claim metadata")
            digest = goal_digest(goal)
            escalations = validate_escalations(raw_escalations)
        except GoalContractError:
            raise GitHubError("invalid_task_goal_record") from None
        if task.get("goal_sha256") != digest:
            raise GitHubError("invalid_task_goal_record")
        self._require_task_proposal_authority(
            claim_authority,
            task_id=task_id,
            head_sha=head_sha,
        )
        return goal, digest, escalations

    @staticmethod
    def _require_task_proposal_authority(
        claim_authority: Mapping[str, Any] | None,
        *,
        task_id: str,
        head_sha: str,
    ) -> None:
        try:
            authority = canonical_claim_authority(claim_authority or {})
        except ClaimAuthorityError:
            raise GitHubError("service_claim_authority_required") from None
        if (
            authority.get("task_id") != task_id
            or authority.get("handoff_commit_sha") != head_sha
            or authority.get("status") != "handed_off"
        ):
            raise GitHubError("task_proposal_authority_mismatch")

    def _committed_task_goal(
        self,
        owner_repo: str,
        *,
        task_id: str,
        head_sha: str,
        base_sha: str,
        claim_authority: Mapping[str, Any] | None,
    ) -> tuple[Mapping[str, Any] | None, str | None, tuple[str, ...]]:
        if re.fullmatch(r"[0-9]{4}", task_id) is None:
            raise GitHubError("invalid_task_id")
        task = self._committed_task_record(
            owner_repo, task_id=task_id, ref=head_sha
        )
        try:
            base = self._committed_task_record(
                owner_repo,
                task_id=task_id,
                ref=base_sha,
            )
        except GitHubError as exc:
            if exc.code in {"invalid_task_goal_record", "not_found"}:
                return None, None, ("ambiguous_goal",)
            raise
        if base.get("status") != "pending":
            return None, None, ("ambiguous_goal",)
        immutable_fields = (set(base) | set(task)) - _TASK_MUTABLE_ON_CLAIM
        if any(
            task.get(field) != base.get(field)
            for field in immutable_fields
        ):
            raise GitHubError("task_base_authority_mismatch")
        if "goal" not in task:
            # Legacy tasks remain readable and explicitly human-routable, but
            # can never be upgraded in place into autonomous authority.
            return None, None, ("ambiguous_goal",)
        goal = task.get("goal")
        raw_escalations = task.get("escalation_reasons", [])
        try:
            if not isinstance(goal, Mapping):
                raise GoalContractError("goal contract is missing")
            digest = goal_digest(goal)
            escalations = validate_escalations(raw_escalations)
        except GoalContractError:
            raise GitHubError("invalid_task_goal_record") from None
        self._require_service_claim_authority(
            task,
            claim_authority=claim_authority,
            goal_sha256=digest,
            task_id=task_id,
            head_sha=head_sha,
        )
        return goal, digest, escalations

    @staticmethod
    def _require_service_claim_authority(
        task: Mapping[str, Any],
        *,
        claim_authority: Mapping[str, Any] | None,
        goal_sha256: str,
        task_id: str,
        head_sha: str,
    ) -> None:
        """Bind task lifecycle metadata to the authenticated service claim.

        Git claim refs are cooperative receipts only. Autonomous authority comes
        from the coordination service's transactional claim and immutable handoff.
        """

        if not isinstance(claim_authority, Mapping):
            raise GitHubError("service_claim_authority_required")
        try:
            claim_authority = canonical_claim_authority(claim_authority)
        except ClaimAuthorityError:
            raise GitHubError("service_claim_authority_required") from None
        if (
            claim_authority.get("task_id") != task_id
            or claim_authority.get("handoff_commit_sha") != head_sha
            or task.get("status") not in {"claimed", "in_progress", "completed"}
            or task.get("claimed_by") != claim_authority["agent_principal_id"]
            or task.get("runtime") != claim_authority["runtime"]
            or task.get("claimed_at") != claim_authority["claimed_at"]
        ):
            raise GitHubError("task_service_claim_mismatch")
        acknowledgement = task.get("writer_goal_acknowledgement")
        expected_acknowledgement = {
            "agent_id": claim_authority["agent_principal_id"],
            "runtime": claim_authority["runtime"],
            "vendor": claim_authority["vendor"],
            "goal_sha256": goal_sha256,
            "acknowledged_at": task.get("claimed_at"),
        }
        if acknowledgement != expected_acknowledgement:
            raise GitHubError("task_service_claim_mismatch")

    def _committed_task_record(
        self,
        owner_repo: str,
        *,
        task_id: str,
        ref: str,
    ) -> dict[str, Any]:
        encoded_ref = quote(ref, safe="")
        path = f".agents/tasks/{task_id}.json"
        response = self._transport.request(
            "GET",
            f"/repos/{owner_repo}/contents/{path}?ref={encoded_ref}",
        )
        content = response.get("content")
        if (
            response.get("type") != "file"
            or response.get("path") != path
            or response.get("encoding") != "base64"
            or not isinstance(content, str)
            or len(content) > ((_TASK_RECORD_MAX_BYTES + 2) // 3 * 4)
        ):
            raise GitHubError("invalid_task_goal_record")
        try:
            decoded = base64.b64decode(content, validate=True)
            if len(decoded) > _TASK_RECORD_MAX_BYTES:
                raise ValueError
            task = json.loads(decoded)
        except (ValueError, UnicodeError, json.JSONDecodeError):
            raise GitHubError("invalid_task_goal_record") from None
        if not isinstance(task, dict) or task.get("id") != task_id:
            raise GitHubError("invalid_task_goal_record")
        try:
            validate_task(task)
        except ValidationError:
            raise GitHubError("invalid_task_goal_record") from None
        return task

    def resolve_pull_request_subject(
        self,
        *,
        head_sha: str,
        base_sha: str,
        target_branch: str,
    ) -> Mapping[str, Any]:
        """Reconcile the exact open PR immediately before a governed merge."""

        resolver = getattr(self._transport, "resolve_pull_request", None)
        if resolver is None:
            raise GitHubError("pull_request_verifier_unavailable")
        subject = resolver(
            head_sha=head_sha,
            base_sha=base_sha,
            target_branch=target_branch,
        )
        if (
            not isinstance(subject, Mapping)
            or subject.get("state") != "OPEN"
            or subject.get("head_sha") != head_sha
            or subject.get("base_sha") != base_sha
            or subject.get("target_branch") != target_branch
        ):
            raise GitHubError("invalid_pull_request_subject")
        return subject

    def resolve_merged_pull_request_subject(
        self,
        *,
        head_sha: str,
        target_branch: str,
        pull_request_number: int,
        pull_request_node_id: str,
        merge_commit_sha: str,
    ) -> Mapping[str, Any]:
        """Reconcile the exact merged PR after a lost merge response."""

        resolver = getattr(self._transport, "resolve_merged_pull_request", None)
        if resolver is None:
            raise GitHubError("pull_request_verifier_unavailable")
        subject = resolver(
            head_sha=head_sha,
            target_branch=target_branch,
            pull_request_number=pull_request_number,
            pull_request_node_id=pull_request_node_id,
            merge_commit_sha=merge_commit_sha,
        )
        if (
            not isinstance(subject, Mapping)
            or subject.get("state") != "MERGED"
            or subject.get("number") != pull_request_number
            or subject.get("node_id") != pull_request_node_id
            or subject.get("head_sha") != head_sha
            or subject.get("target_branch") != target_branch
            or subject.get("merge_commit_sha") != merge_commit_sha
        ):
            raise GitHubError("invalid_pull_request_subject")
        return subject

    def observe_target(self, *, repository: str, target_branch: str) -> str:
        """Return the exact protected-ref object ID through the trusted transport."""

        owner_repo = self._repository(repository)
        self._ref_segment(target_branch)
        return self._current_target(owner_repo, target_branch)

    def observe_merge(
        self, subject: HistoricalMergeSubject, *, guard: Callable[[], None],
    ) -> HistoricalMergeObservation:
        """Read an exact past merge without staging, CI, status writes or CAS."""

        if not isinstance(subject, HistoricalMergeSubject):
            raise GitHubError("invalid_historical_merge_subject")
        guard()
        pull = self.resolve_merged_pull_request_subject(
            head_sha=subject.head_sha,
            target_branch=subject.target_branch,
            pull_request_number=subject.pull_request_number,
            pull_request_node_id=subject.pull_request_node_id,
            merge_commit_sha=subject.merge_commit_sha,
        )
        if (
            type(pull.get("repository_id")) is not int
            or pull.get("repository_id") != subject.repository_id
            or pull.get("repository_node_id") != subject.repository_node_id
        ):
            raise GitHubError("historical_merge_repository_mismatch")
        guard()
        commit = self._transport.request(
            "GET", f"/repos/{subject.repository}/git/commits/{subject.merge_commit_sha}",
        )
        if _nested(commit, "sha") != subject.merge_commit_sha:
            raise GitHubError("prospective_merge_identity_mismatch")
        if _nested(commit, "tree", "sha") != subject.merge_tree_sha:
            raise GitHubError("prospective_merge_tree_mismatch")
        _require_exact_parents(commit, subject.target_sha, subject.head_sha)
        guard()
        observed_at = self._clock()
        if not isinstance(observed_at, datetime) or observed_at.tzinfo is None:
            raise GitHubError("invalid_merge_observation_time")
        return HistoricalMergeObservation(
            subject=subject,
            merged_at=pull.get("merged_at"),
            observed_at=observed_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        )

    def verify_task_coordination_metadata(
        self,
        *,
        repository: str,
        task_id: str,
        head_sha: str,
        base_sha: str,
        claim_authority: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Re-read the exact claimed task and its authority ref before merge."""

        owner_repo = self._repository(repository)
        goal, digest, escalations = self._committed_task_goal(
            owner_repo,
            task_id=task_id,
            head_sha=head_sha,
            base_sha=base_sha,
            claim_authority=claim_authority,
        )
        if goal is None or digest is None:
            raise GitHubError(
                "legacy_goal_contract_required",
                details={"human_escalation_required": True},
            )
        return {
            "path": f".agents/tasks/{task_id}.json",
            "goal_sha256": digest,
            "escalation_reasons": list(escalations),
            "goal_contract": dict(goal),
        }

    def verify_task_proposal_metadata(
        self,
        *,
        repository: str,
        task_id: str,
        head_sha: str,
        base_sha: str,
        claim_authority: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Re-read the exact task-only proposal at the final merge boundary."""

        owner_repo = self._repository(repository)
        goal, digest, escalations = self._committed_task_proposal(
            owner_repo,
            task_id=task_id,
            head_sha=head_sha,
            base_sha=base_sha,
            claim_authority=claim_authority,
        )
        return {
            "path": f".agents/tasks/{task_id}.json",
            "goal_sha256": digest,
            "escalation_reasons": list(escalations),
            "goal_contract": dict(goal),
        }

    def _derive_changed_paths(
        self, owner_repo: str, *, base_sha: str, head_sha: str
    ) -> tuple[str, ...]:
        comparison = self._transport.request(
            "GET",
            f"/repos/{owner_repo}/compare/{base_sha}...{head_sha}{_COMPARE_QUERY}",
        )
        if (
            comparison.get("status") != "ahead"
            or _nested(comparison, "base_commit", "sha") != base_sha
            or _nested(comparison, "merge_base_commit", "sha") != base_sha
        ):
            raise GitHubError("submission_not_descended_from_base")
        ahead_by = comparison.get("ahead_by")
        behind_by = comparison.get("behind_by")
        total_commits = comparison.get("total_commits")
        commits = comparison.get("commits")
        if (
            not isinstance(ahead_by, int)
            or isinstance(ahead_by, bool)
            or ahead_by <= 0
            or not isinstance(behind_by, int)
            or isinstance(behind_by, bool)
            or behind_by != 0
            or not isinstance(total_commits, int)
            or isinstance(total_commits, bool)
            or total_commits != ahead_by
            or ahead_by > 100
            or not isinstance(commits, list)
            or len(commits) != total_commits
            or not commits
            or not isinstance(commits[-1], Mapping)
            or commits[-1].get("sha") != head_sha
        ):
            raise GitHubError("invalid_compare_response")
        for commit in commits:
            if not isinstance(commit, Mapping):
                raise GitHubError("invalid_compare_response")
            _require_sha(commit.get("sha"), "compare_commit_sha")

        files = comparison.get("files")
        if not isinstance(files, list) or not files or len(files) >= 300:
            raise GitHubError("compare_files_missing_or_truncated")
        derived_paths: set[str] = set()
        for changed in files:
            if not isinstance(changed, Mapping):
                raise GitHubError("invalid_compare_response")
            filename = _valid_repository_path(changed.get("filename"))
            derived_paths.add(filename)
            if changed.get("status") == "renamed":
                derived_paths.add(_valid_repository_path(changed.get("previous_filename")))
        if not derived_paths:
            raise GitHubError("submission_has_no_changes")
        return tuple(sorted(derived_paths))

    def _validate_spec(self, spec: MergeCandidateSpec) -> tuple[str, str]:
        owner_repo = self._repository(spec.repository)
        self._ref_segment(spec.target_branch)
        _require_sha(spec.target_sha, "target_sha")
        _require_sha(spec.head_sha, "head_sha")
        if spec.target_sha == spec.head_sha:
            raise GitHubError("head_equals_target")
        self._validate_required_checks(spec.required_checks)
        return owner_repo, self._staging_ref(spec.candidate_id)

    def construct_candidate(self, spec: MergeCandidateSpec) -> StagedMergeCandidate:
        """Construct a merge through GitHub; never accept a proposed commit."""

        owner_repo, staging_ref = self._validate_spec(spec)
        staging_branch = self._staging_branch(spec.candidate_id)
        observed_target = self._current_target(owner_repo, spec.target_branch)
        if observed_target != spec.target_sha:
            raise GitHubTargetMoved(observed_target)

        encoded_staging = self._ref_segment(staging_branch)
        staging_path = f"/repos/{owner_repo}/git/ref/heads/{encoded_staging}"
        try:
            existing = self._transport.request("GET", staging_path)
        except GitHubError as exc:
            if exc.code != "not_found":
                raise
        else:
            existing_sha = _nested(existing, "object", "sha")
            _require_sha(existing_sha, "staging_sha")
            # No service-persisted identity was supplied, so an existing ref is
            # not evidence. Re-root it instead of adopting an arbitrary tree.
            self._transport.request("DELETE", staging_path)

        created = self._transport.request(
            "POST",
            f"/repos/{owner_repo}/git/refs",
            body={"ref": staging_ref, "sha": spec.target_sha},
        )
        if _nested(created, "object", "sha") != spec.target_sha:
            raise GitHubError("staging_ref_root_mismatch")

        merge_response = self._transport.request(
            "POST",
            f"/repos/{owner_repo}/merges",
            body={
                "base": staging_branch,
                "head": spec.head_sha,
                "commit_message": _candidate_commit_message(spec.candidate_id),
            },
        )
        merge_sha = _nested(merge_response, "sha")
        merge_tree = _nested(merge_response, "commit", "tree", "sha")
        _require_sha(merge_sha, "prospective_merge_sha")
        _require_sha(merge_tree, "prospective_tree_sha")
        _require_exact_parents(merge_response, spec.target_sha, spec.head_sha)

        candidate = StagedMergeCandidate(
            candidate_id=spec.candidate_id,
            repository=spec.repository,
            target_branch=spec.target_branch,
            target_sha=spec.target_sha,
            head_sha=spec.head_sha,
            prospective_merge_sha=merge_sha,
            prospective_tree_sha=merge_tree,
            staging_ref=staging_ref,
            required_checks=spec.required_checks,
        )
        self._verify_candidate_identity(candidate, allow_merged_target=False)
        return candidate

    def verify_candidate(self, candidate: StagedMergeCandidate) -> Mapping[str, str]:
        """Reconcile a persisted candidate and poll its app-bound checks."""

        self._verify_candidate_identity(candidate, allow_merged_target=False)
        return self.verify_required_checks(candidate)

    def publish_isolated_verification(
        self,
        candidate: StagedMergeCandidate,
        *,
        producer_id: str,
        output_sha256: str,
        signature: str,
    ) -> bool:
        """Publish only the minimal controller-attested trusted-CI result.

        Ordinary candidates do not need this additional check.  For changes to
        workflow control files, the integration App creates the check-run on
        the exact service-created prospective merge SHA; no agent credential
        can choose its name, SHA, App identity, or conclusion.
        """

        self._verify_candidate_identity(candidate, allow_merged_target=False)
        owner_repo = self._repository(candidate.repository)
        paths = self._derive_changed_paths(
            owner_repo,
            base_sha=candidate.target_sha,
            head_sha=candidate.head_sha,
        )
        if not _touches_trusted_ci_control(paths):
            return False
        check_name = self._isolated_verification_check
        if check_name is None:
            raise GitHubError(
                "trusted_ci_self_modification_requires_isolated_verification",
                details={"trusted_ci_paths": _trusted_ci_paths(paths)},
            )
        if (
            not isinstance(producer_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", producer_id)
            or not isinstance(output_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", output_sha256)
            or not isinstance(signature, str)
            or not re.fullmatch(r"[0-9a-f]{64}", signature)
        ):
            raise GitHubError("invalid_isolated_verification_attestation")
        result = self._transport.request(
            "POST",
            f"/repos/{owner_repo}/check-runs",
            body={
                "name": check_name,
                "head_sha": candidate.prospective_merge_sha,
                "status": "completed",
                "conclusion": "success",
                "external_id": (f"agentic-isolated:{candidate.candidate_id}:{output_sha256}"),
                "output": {
                    "title": "Isolated governance verification passed",
                    "summary": f"producer={producer_id};output_sha256={output_sha256}",
                },
            },
        )
        app = result.get("app")
        if (
            result.get("name") != check_name
            or result.get("head_sha") != candidate.prospective_merge_sha
            or result.get("status") != "completed"
            or result.get("conclusion") != "success"
            or not isinstance(app, Mapping)
            or app.get("id") != self._integration_app_id
        ):
            raise GitHubError("isolated_verification_publish_mismatch")
        return True

    def _verify_candidate_identity(
        self,
        candidate: StagedMergeCandidate,
        *,
        allow_merged_target: bool,
    ) -> str:
        spec = MergeCandidateSpec(
            candidate_id=candidate.candidate_id,
            repository=candidate.repository,
            target_branch=candidate.target_branch,
            target_sha=candidate.target_sha,
            head_sha=candidate.head_sha,
            required_checks=candidate.required_checks,
        )
        owner_repo, expected_staging = self._validate_spec(spec)
        if candidate.staging_ref != expected_staging:
            raise GitHubError("staging_ref_binding_mismatch")
        _require_sha(candidate.prospective_merge_sha, "prospective_merge_sha")
        _require_sha(candidate.prospective_tree_sha, "prospective_tree_sha")

        current_target = self._current_target(owner_repo, candidate.target_branch)
        allowed_targets = {candidate.target_sha}
        if allow_merged_target:
            allowed_targets.add(candidate.prospective_merge_sha)
        if current_target not in allowed_targets:
            raise GitHubTargetMoved(current_target)

        staging_branch = candidate.staging_ref.removeprefix("refs/heads/")
        encoded = self._ref_segment(staging_branch)
        ref = self._transport.request("GET", f"/repos/{owner_repo}/git/ref/heads/{encoded}")
        if _nested(ref, "object", "sha") != candidate.prospective_merge_sha:
            raise GitHubError("staging_ref_collision")

        commit = self._transport.request(
            "GET",
            f"/repos/{owner_repo}/git/commits/{candidate.prospective_merge_sha}",
        )
        if _nested(commit, "sha") != candidate.prospective_merge_sha:
            raise GitHubError("prospective_merge_identity_mismatch")
        if _nested(commit, "tree", "sha") != candidate.prospective_tree_sha:
            raise GitHubError("prospective_merge_tree_mismatch")
        _require_exact_parents(commit, candidate.target_sha, candidate.head_sha)
        return current_target

    def verify_required_checks(self, candidate: StagedMergeCandidate) -> Mapping[str, str]:
        self._validate_required_checks(candidate.required_checks)
        owner_repo = self._repository(candidate.repository)
        changed_paths = self._derive_changed_paths(
            owner_repo,
            base_sha=candidate.target_sha,
            head_sha=candidate.head_sha,
        )
        check_apps = self._check_apps_for_paths(candidate.required_checks, changed_paths)
        try:
            return self._verified_checks_for_sha(
                owner_repo, candidate.prospective_merge_sha, check_apps
            )
        except GitHubError as exc:
            self._raise_isolated_verification_error_if_needed(changed_paths, exc)
            raise

    def _check_apps_for_paths(
        self, required_checks: tuple[str, ...], paths: tuple[str, ...]
    ) -> dict[str, int]:
        self._validate_required_checks(required_checks)
        checks = {name: self._required_check_apps[name] for name in required_checks}
        if _touches_trusted_ci_control(paths):
            if self._isolated_verification_check is None:
                raise GitHubError(
                    "trusted_ci_self_modification_requires_isolated_verification",
                    details={"trusted_ci_paths": _trusted_ci_paths(paths)},
                )
            checks[self._isolated_verification_check] = self._integration_app_id
        return checks

    @staticmethod
    def _raise_isolated_verification_error_if_needed(
        paths: tuple[str, ...], exc: GitHubError
    ) -> None:
        if _touches_trusted_ci_control(paths) and exc.code == "required_checks_incomplete":
            raise GitHubError(
                "trusted_ci_self_modification_requires_isolated_verification",
                details={
                    "trusted_ci_paths": _trusted_ci_paths(paths),
                    **exc.details,
                },
            ) from None

    def _check_observations_for_sha(
        self, owner_repo: str, sha: str, expected_check_apps: Mapping[str, int]
    ) -> tuple[dict[str, list[str]], dict[str, list[int]]]:
        response = self._transport.request(
            "GET",
            f"/repos/{owner_repo}/commits/{sha}/check-runs{_CHECK_RUN_QUERY}",
        )
        check_runs = response.get("check_runs")
        total_count = response.get("total_count")
        if (
            not isinstance(check_runs, list)
            or not isinstance(total_count, int)
            or isinstance(total_count, bool)
            or total_count != len(check_runs)
            or total_count > 100
        ):
            raise GitHubError("invalid_check_run_response")

        matching: dict[str, list[str]] = {name: [] for name in expected_check_apps}
        observed_apps: dict[str, list[int]] = {name: [] for name in expected_check_apps}
        for check in check_runs:
            if not isinstance(check, Mapping):
                raise GitHubError("invalid_check_run_response")
            name = check.get("name")
            if not isinstance(name, str):
                raise GitHubError("invalid_check_run_response")
            if name not in matching:
                continue
            app = check.get("app")
            app_id = app.get("id") if isinstance(app, Mapping) else None
            if isinstance(app_id, int) and not isinstance(app_id, bool):
                observed_apps[str(name)].append(app_id)
            if app_id != expected_check_apps[str(name)]:
                continue
            status = check.get("status")
            conclusion = check.get("conclusion")
            value = str(conclusion) if status == "completed" else str(status)
            matching[str(name)].append(value)
        return matching, observed_apps

    def _verified_checks_for_sha(
        self, owner_repo: str, sha: str, expected_check_apps: Mapping[str, int]
    ) -> Mapping[str, str]:
        matching, observed_apps = self._check_observations_for_sha(
            owner_repo, sha, expected_check_apps
        )

        verified: dict[str, str] = {}
        pending: dict[str, Mapping[str, Any]] = {}
        for required in expected_check_apps:
            values = matching[required]
            if not values or any(value != "success" for value in values):
                pending[required] = {
                    "expected_app_id": expected_check_apps[required],
                    "observed_app_ids": sorted(set(observed_apps[required])),
                    "states": values,
                }
            else:
                verified[required] = "success"
        if pending:
            raise GitHubError("required_checks_incomplete", details={"checks": pending})
        return verified

    def _publish_quorum(self, candidate: StagedMergeCandidate) -> None:
        owner_repo = self._repository(candidate.repository)
        result = self._transport.request(
            "POST",
            f"/repos/{owner_repo}/statuses/{candidate.prospective_merge_sha}",
            body={
                "state": "success",
                "context": self._governance_check,
                "description": "Exact-SHA autonomous quorum satisfied",
            },
        )
        if result.get("state") != "success" or result.get("context") != self._governance_check:
            raise GitHubError("governance_check_publish_mismatch")

    def _require_open_pull_request_binding(
        self,
        candidate: StagedMergeCandidate,
        *,
        pull_request_number: int,
        pull_request_node_id: str,
    ) -> None:
        subject = self.resolve_pull_request_subject(
            head_sha=candidate.head_sha,
            base_sha=candidate.target_sha,
            target_branch=candidate.target_branch,
        )
        if (
            subject.get("number") != pull_request_number
            or subject.get("node_id") != pull_request_node_id
        ):
            raise GitHubError("invalid_pull_request_subject")

    def merge(
        self,
        candidate: StagedMergeCandidate,
        *,
        pull_request_number: int,
        pull_request_node_id: str,
        before_cas: Callable[[], None] | None = None,
    ) -> str:
        """CAS the protected ref after the final live PR/check revalidation.

        GitHub does not expose one transaction spanning PR state, check runs and
        a low-level ref CAS.  The App therefore re-reads app-bound checks and
        the exact PR subject after publishing quorum, immediately before the
        CAS, and fails closed on every observed mismatch.
        """

        if (
            isinstance(pull_request_number, bool)
            or not isinstance(pull_request_number, int)
            or pull_request_number <= 0
            or not isinstance(pull_request_node_id, str)
            or not pull_request_node_id
        ):
            raise GitHubError("invalid_pull_request_subject")

        current_target = self._verify_candidate_identity(candidate, allow_merged_target=True)
        self.verify_required_checks(candidate)
        if current_target == candidate.prospective_merge_sha:
            self.resolve_merged_pull_request_subject(
                head_sha=candidate.head_sha,
                target_branch=candidate.target_branch,
                pull_request_number=pull_request_number,
                pull_request_node_id=pull_request_node_id,
                merge_commit_sha=candidate.prospective_merge_sha,
            )
            return candidate.prospective_merge_sha

        self._publish_quorum(candidate)
        current_target = self._verify_candidate_identity(candidate, allow_merged_target=True)
        if current_target == candidate.prospective_merge_sha:
            self.resolve_merged_pull_request_subject(
                head_sha=candidate.head_sha,
                target_branch=candidate.target_branch,
                pull_request_number=pull_request_number,
                pull_request_node_id=pull_request_node_id,
                merge_commit_sha=candidate.prospective_merge_sha,
            )
            return candidate.prospective_merge_sha
        if current_target != candidate.target_sha:
            raise GitHubTargetMoved(current_target)
        # Final cross-resource boundary: checks first, PR last, then the exact
        # protected-ref CAS without any intervening service/model action.
        self.verify_required_checks(candidate)
        self._require_open_pull_request_binding(
            candidate,
            pull_request_number=pull_request_number,
            pull_request_node_id=pull_request_node_id,
        )
        if before_cas is not None:
            before_cas()
        updated = self._transport.compare_and_swap_protected_ref(
            before_sha=candidate.target_sha,
            after_sha=candidate.prospective_merge_sha,
        )
        if updated != candidate.prospective_merge_sha:
            raise GitHubError("git_host_returned_unexpected_merge_sha")
        return updated

    def verify_post_merge_signal(self, spec: PostMergeSignalSpec) -> VerifiedPostMergeSignal:
        """Reconcile a model suggestion against live App-bound GitHub state.

        Deployment health is intentionally outside this GitHub-only boundary.
        A deployment adapter must independently implement that signal rather
        than translating free-form worker evidence into authority.
        """

        if not isinstance(spec.merge_id, str) or not _CANDIDATE_ID_RE.fullmatch(spec.merge_id):
            raise GitHubError("invalid_merge_id")
        owner_repo = self._repository(spec.repository)
        self._ref_segment(spec.target_branch)
        _require_sha(spec.previous_target_sha, "previous_target_sha")
        _require_sha(spec.merge_commit_sha, "merge_commit_sha")
        self._validate_required_checks(spec.required_checks)
        if spec.previous_target_sha == spec.merge_commit_sha:
            raise GitHubError("invalid_post_merge_subject")
        if spec.claimed_signal == "deployment_health_threshold":
            raise GitHubError("deployment_health_signal_unsupported")
        if spec.claimed_signal not in {
            "healthy",
            "required_ci_failure",
            "protected_branch_integrity_failure",
        }:
            raise GitHubError("invalid_monitor_signal")

        observed_target = self._current_target(owner_repo, spec.target_branch)
        if spec.claimed_signal == "protected_branch_integrity_failure":
            if observed_target == spec.merge_commit_sha:
                raise GitHubError("post_merge_signal_mismatch")
            return VerifiedPostMergeSignal(
                merge_id=spec.merge_id,
                repository=spec.repository,
                target_branch=spec.target_branch,
                previous_target_sha=spec.previous_target_sha,
                merge_commit_sha=spec.merge_commit_sha,
                observed_target_sha=observed_target,
                signal=spec.claimed_signal,
                checks=(),
                evidence=(
                    "github-protected-ref-mismatch:"
                    f"expected:{spec.merge_commit_sha}:observed:{observed_target}",
                ),
            )
        if observed_target != spec.merge_commit_sha:
            raise GitHubError(
                "post_merge_target_mismatch",
                details={
                    "expected_target_sha": spec.merge_commit_sha,
                    "observed_target_sha": observed_target,
                },
            )

        states, observed_apps = self._check_observations_for_sha(
            owner_repo, spec.merge_commit_sha, self._required_check_apps
        )
        missing_or_pending: dict[str, Mapping[str, Any]] = {}
        failed: dict[str, tuple[str, ...]] = {}
        for name, values in states.items():
            if not values or any(value in {"queued", "in_progress", "pending"} for value in values):
                missing_or_pending[name] = {
                    "expected_app_id": self._required_check_apps[name],
                    "observed_app_ids": sorted(set(observed_apps[name])),
                    "states": list(values),
                }
            elif any(value != "success" for value in values):
                failed[name] = tuple(values)
        if missing_or_pending:
            raise GitHubError("post_merge_signal_pending", details={"checks": missing_or_pending})
        if spec.claimed_signal == "healthy" and failed:
            raise GitHubError("post_merge_signal_mismatch", details={"failed": failed})
        if spec.claimed_signal == "required_ci_failure" and not failed:
            raise GitHubError("post_merge_signal_mismatch")

        check_evidence = tuple(
            "github-post-merge-check:"
            f"{name}:app:{self._required_check_apps[name]}:{','.join(states[name])}"
            for name in sorted(states)
        )
        return VerifiedPostMergeSignal(
            merge_id=spec.merge_id,
            repository=spec.repository,
            target_branch=spec.target_branch,
            previous_target_sha=spec.previous_target_sha,
            merge_commit_sha=spec.merge_commit_sha,
            observed_target_sha=observed_target,
            signal=spec.claimed_signal,
            checks=tuple(sorted(states)),
            evidence=(f"github-post-merge-target:{observed_target}", *check_evidence),
        )

    def _current_target(self, owner_repo: str, branch_name: str) -> str:
        branch = self._ref_segment(branch_name)
        ref = self._transport.request("GET", f"/repos/{owner_repo}/git/ref/heads/{branch}")
        sha = _nested(ref, "object", "sha")
        _require_sha(sha, "target_sha")
        return sha


def _trusted_ci_paths(paths: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        path
        for path in paths
        if path in {".github/workflows", ".github/scripts"}
        or path.startswith(_TRUSTED_CI_CONTROL_PREFIXES)
    )


def _touches_trusted_ci_control(paths: tuple[str, ...]) -> bool:
    return bool(_trusted_ci_paths(paths))


def _candidate_commit_message(candidate_id: str) -> str:
    if not _CANDIDATE_ID_RE.fullmatch(candidate_id):
        raise GitHubError("invalid_candidate_id")
    return f"Agentic governance candidate: {candidate_id}"


def _normalize_check_apps(value: Mapping[str, int]) -> dict[str, int]:
    if not isinstance(value, Mapping) or not value:
        raise ValueError("required_check_apps must be a nonempty mapping")
    result: dict[str, int] = {}
    for name, app_id in value.items():
        _valid_check_name(name)
        result[name] = _positive_app_id(app_id, f"required_check_apps[{name!r}]")
    return result


def _valid_check_name(value: object) -> str:
    if not isinstance(value, str) or value != value.strip() or not _CHECK_NAME_RE.fullmatch(value):
        raise ValueError("check names must be nonempty, trimmed printable strings")
    return value


def _positive_app_id(value: object, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _require_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise GitHubError(f"invalid_{field}")
    return value


def _valid_repository_path(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("/")
        or value.endswith("/")
        or "\x00" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise GitHubError("invalid_repository_path")
    return value


def _require_exact_parents(value: Mapping[str, Any], target_sha: str, head_sha: str) -> None:
    parents = value.get("parents")
    if not isinstance(parents, list):
        raise GitHubError("invalid_git_host_response_missing_parents")
    observed: list[str] = []
    for parent in parents:
        if not isinstance(parent, Mapping):
            raise GitHubError("invalid_git_host_response_missing_parents")
        sha = parent.get("sha")
        _require_sha(sha, "parent_sha")
        observed.append(sha)
    if observed != [target_sha, head_sha]:
        raise GitHubError("prospective_merge_parents_mismatch")


def _nested(value: Mapping[str, Any], *keys: str) -> Any:
    current: Any = value
    for key in keys:
        if not isinstance(current, Mapping) or key not in current:
            raise GitHubError(f"invalid_git_host_response_missing_{key}")
        current = current[key]
    return current
