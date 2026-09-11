"""Runtime-neutral autonomous assignment worker.

The service selects assignments and supplies immutable input.  This controller
only validates that input, exchanges a polling credential for the exact
single-assignment credential, runs an injected fresh-context adapter, and maps
its typed result to the canonical service operation.  It never selects a
reviewer or treats a vendor runtime as authority.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from agentic_task.backend import CoordinationBackend
from agentic_task.attestation import HMACWorkerAttestor, WorkerAttestationBinding
from agentic_task.isolated_runner import IsolatedRunner, RunnerResult
from agentic_task.rollback import RollbackExecution, RollbackExecutor
from agentic_task.record_policy import SECRET_IDENTITY_KEYS
from agentic_task.reviewer_policy import (
    REVIEWER_SYSTEM_POLICY_SHA256,
    REVIEWER_SYSTEM_POLICY_VERSION,
)


_REVIEW_PURPOSES = frozenset({"primary_review", "replacement_review"})
_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_CANDIDATE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_STAGING_REF = re.compile(r"refs/heads/agentic-integration/[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_DEFAULT_GIT_EXECUTABLE = Path("/usr/bin/git")
_FIXED_REMOTE_GIT_ENVIRONMENT = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "XDG_CONFIG_HOME": "/nonexistent",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_GRAFT_FILE": "/dev/null",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_PROTOCOL_FROM_USER": "0",
}
_SENSITIVE_KEYS = SECRET_IDENTITY_KEYS


class WorkerError(RuntimeError):
    """Stable fail-closed worker error that never includes untrusted content."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class VerificationPlan:
    repository: Path
    command: tuple[str, ...]
    image_digest: str
    timeout_seconds: int = 900

    def __post_init__(self) -> None:
        if (
            not self.repository.is_absolute()
            or not self.command
            or "@sha256:" not in self.image_digest
            or not 1 <= self.timeout_seconds <= 3600
        ):
            raise ValueError("verification plan must be exact, pinned, and bounded")


@dataclass(frozen=True)
class WorkerContext:
    assignment: Mapping[str, Any]
    input_bundle: Mapping[str, Any]
    isolated_verification: RunnerResult | None
    merge_candidate: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ReviewDecision:
    verdict: str
    findings: tuple[Mapping[str, Any], ...] = ()
    checks: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    escalation_reasons: tuple[str, ...] = ()
    goal_attestation: Mapping[str, str] | None = None


@dataclass(frozen=True)
class AdjudicationResult:
    decisions: Mapping[str, str]


@dataclass(frozen=True)
class IntegrationDecision:
    approved: bool = True


@dataclass(frozen=True)
class MonitorDecision:
    """A non-authoritative signal suggestion, reconciled by the service gateway."""

    signal: str


@dataclass(frozen=True)
class RollbackProposalDecision:
    """Non-authoritative proposal; controller owns all Git and coordination fields."""

    reason: str


WorkerDecision = (
    ReviewDecision
    | AdjudicationResult
    | IntegrationDecision
    | MonitorDecision
    | RollbackProposalDecision
)


class WorkerAdapter(Protocol):
    def evaluate(self, context: WorkerContext) -> WorkerDecision: ...


ScopedBackendFactory = Callable[[str], CoordinationBackend]
RequestIDFactory = Callable[[str, str], str]
CandidateFetcher = Callable[[Path, Mapping[str, Any]], None]
SubmissionFetcher = Callable[[Mapping[str, Any], Mapping[str, Any]], None]


class GitSubmissionFetcher:
    """Materialize an immutable assignment checkout from the canonical remote.

    Remote credentials are used only in a temporary bare repository.  Objects
    are copied into the worker clone through the local file protocol after all
    requested commit IDs have been verified, so mutable clone configuration
    cannot redirect the credential-bearing fetch.
    """

    def __init__(
        self,
        repository: Path,
        *,
        remote_url: str,
        git_executable: Path = _DEFAULT_GIT_EXECUTABLE,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        resolved = repository.resolve()
        if not repository.is_absolute() or not resolved.is_dir():
            raise ValueError("submission repository must be an existing absolute directory")
        self._repository = resolved
        self._remote_url = _trusted_https_remote(remote_url)
        self._git_executable = _trusted_git_executable(git_executable)
        self._run = run
        self._environment = _remote_git_environment(environment)

    def __call__(self, assignment: Mapping[str, Any], input_bundle: Mapping[str, Any]) -> None:
        assignment_id = assignment.get("assignment_id")
        submission_id = assignment.get("submission_id")
        checkout = input_bundle.get("checkout")
        if (
            not isinstance(assignment_id, str)
            or not _CANDIDATE_ID.fullmatch(assignment_id)
            or not isinstance(submission_id, str)
            or not _CANDIDATE_ID.fullmatch(submission_id)
            or not isinstance(checkout, Mapping)
        ):
            raise WorkerError(
                "invalid_assignment_checkout", "assignment checkout binding is invalid"
            )
        commits: dict[str, str] = {}
        for name in ("base", "head", "target"):
            value = checkout.get(f"{name}_sha")
            if not isinstance(value, str) or not _FULL_SHA.fullmatch(value):
                raise WorkerError(
                    "invalid_assignment_checkout", "assignment checkout binding is invalid"
                )
            commits[name] = value

        with tempfile.TemporaryDirectory(prefix="agentic-submission-fetch-") as temporary:
            bare = Path(temporary) / "submission.git"
            self._git(
                ["init", "--bare", "--quiet", str(bare)],
                timeout=30,
                environment=_local_git_environment(self._environment),
            )
            remote_refspecs = [f"+{sha}:refs/agentic/{name}" for name, sha in commits.items()]
            self._git(
                [
                    "-C",
                    str(bare),
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--force",
                    self._remote_url,
                    *remote_refspecs,
                ],
                timeout=120,
                environment=self._environment,
                https=True,
            )
            for name, sha in commits.items():
                self._assert_commit(
                    bare,
                    f"refs/agentic/{name}",
                    sha,
                    environment=_local_git_environment(self._environment),
                )
            local_prefix = f"refs/agentic/assignments/{assignment_id}"
            local_refspecs = [f"+refs/agentic/{name}:{local_prefix}/{name}" for name in commits]
            self._git(
                [
                    "-C",
                    str(self._repository),
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--force",
                    str(bare),
                    *local_refspecs,
                ],
                timeout=60,
                environment=_local_git_environment(self._environment),
                local=True,
            )
        for name, sha in commits.items():
            self._assert_commit(
                self._repository,
                f"refs/agentic/assignments/{assignment_id}/{name}",
                sha,
                environment=_local_git_environment(self._environment),
            )

    def _git(
        self,
        arguments: list[str],
        *,
        timeout: int,
        environment: Mapping[str, str],
        https: bool = False,
        local: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        command = [
            self._git_executable,
            "--no-replace-objects",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.ext.allow=never",
            "-c",
            "credential.helper=",
            "-c",
            "core.sshCommand=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.attributesFile=/dev/null",
            "-c",
            "commit.gpgSign=false",
        ]
        if https:
            command.extend(
                [
                    "-c",
                    "protocol.https.allow=always",
                    "-c",
                    "http.followRedirects=false",
                    "-c",
                    "http.sslVerify=true",
                    "-c",
                    "credential.useHttpPath=true",
                ]
            )
        if local:
            command.extend(["-c", "protocol.file.allow=always"])
        completed = self._run(
            [*command, *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=dict(environment),
        )
        if completed.returncode != 0:
            raise WorkerError("submission_fetch_failed", "assignment commits could not be fetched")
        return completed

    def _assert_commit(
        self,
        repository: Path,
        ref: str,
        expected_sha: str,
        *,
        environment: Mapping[str, str],
    ) -> None:
        resolved = self._git(
            ["-C", str(repository), "rev-parse", "--verify", f"{ref}^{{commit}}"],
            timeout=30,
            environment=environment,
        )
        if resolved.stdout.strip().lower() != expected_sha:
            raise WorkerError(
                "submission_fetch_mismatch", "fetched assignment commit SHA is not exact"
            )


class GitCandidateFetcher:
    """Fetch only the service-created integration ref into a provisioned clone."""

    def __init__(
        self,
        *,
        remote_url: str,
        git_executable: Path = _DEFAULT_GIT_EXECUTABLE,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self._remote_url = _trusted_https_remote(remote_url)
        self._git_executable = _trusted_git_executable(git_executable)
        self._run = run
        self._environment = _remote_git_environment(environment)

    def __call__(self, repository: Path, candidate: Mapping[str, Any]) -> None:
        repository = repository.resolve()
        candidate_id = candidate.get("candidate_id")
        staging_ref = candidate.get("staging_ref")
        prospective_sha = candidate.get("prospective_merge_sha")
        prospective_tree_sha = candidate.get("prospective_tree_sha")
        target_sha = candidate.get("target_sha")
        head_sha = candidate.get("head_sha")
        if (
            not repository.is_dir()
            or not isinstance(candidate_id, str)
            or not _CANDIDATE_ID.fullmatch(candidate_id)
            or not isinstance(staging_ref, str)
            or not _STAGING_REF.fullmatch(staging_ref)
            or staging_ref != f"refs/heads/agentic-integration/{candidate_id}"
            or not isinstance(prospective_sha, str)
            or not _FULL_SHA.fullmatch(prospective_sha)
            or not isinstance(prospective_tree_sha, str)
            or not _FULL_SHA.fullmatch(prospective_tree_sha)
            or not isinstance(target_sha, str)
            or not _FULL_SHA.fullmatch(target_sha)
            or not isinstance(head_sha, str)
            or not _FULL_SHA.fullmatch(head_sha)
        ):
            raise WorkerError("invalid_merge_candidate", "merge candidate binding is invalid")
        local_ref = f"refs/agentic/candidates/{candidate_id}"
        with tempfile.TemporaryDirectory(prefix="agentic-candidate-fetch-") as temporary:
            bare = Path(temporary) / "candidate.git"
            self._git(
                ["init", "--bare", "--quiet", str(bare)],
                timeout=30,
                environment=_local_git_environment(self._environment),
            )
            self._git(
                [
                    "-C",
                    str(bare),
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--force",
                    self._remote_url,
                    f"+{staging_ref}:refs/agentic/candidate",
                ],
                timeout=120,
                environment=self._environment,
                https=True,
            )
            self._assert_candidate(
                bare,
                "refs/agentic/candidate",
                prospective_sha=prospective_sha,
                prospective_tree_sha=prospective_tree_sha,
                target_sha=target_sha,
                head_sha=head_sha,
                environment=_local_git_environment(self._environment),
            )
            self._git(
                [
                    "-C",
                    str(repository),
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--force",
                    str(bare),
                    f"+refs/agentic/candidate:{local_ref}",
                ],
                timeout=60,
                environment=_local_git_environment(self._environment),
                local=True,
            )
        self._assert_candidate(
            repository,
            local_ref,
            prospective_sha=prospective_sha,
            prospective_tree_sha=prospective_tree_sha,
            target_sha=target_sha,
            head_sha=head_sha,
            environment=_local_git_environment(self._environment),
        )

    def _git(
        self,
        arguments: list[str],
        *,
        timeout: int,
        environment: Mapping[str, str],
        https: bool = False,
        local: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        command = [
            self._git_executable,
            "--no-replace-objects",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.ext.allow=never",
            "-c",
            "credential.helper=",
            "-c",
            "core.sshCommand=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.attributesFile=/dev/null",
            "-c",
            "commit.gpgSign=false",
        ]
        if https:
            command.extend(
                [
                    "-c",
                    "protocol.https.allow=always",
                    "-c",
                    "http.followRedirects=false",
                    "-c",
                    "http.sslVerify=true",
                    "-c",
                    "credential.useHttpPath=true",
                ]
            )
        if local:
            command.extend(["-c", "protocol.file.allow=always"])
        completed = self._run(
            [*command, *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=dict(environment),
        )
        if completed.returncode != 0:
            raise WorkerError("candidate_fetch_failed", "merge candidate could not be fetched")
        return completed

    def _assert_candidate(
        self,
        repository: Path,
        ref: str,
        *,
        prospective_sha: str,
        prospective_tree_sha: str,
        target_sha: str,
        head_sha: str,
        environment: Mapping[str, str],
    ) -> None:
        resolved = self._git(
            [
                "-C",
                str(repository),
                "show",
                "--no-patch",
                "--format=%H%n%P%n%T",
                ref,
            ],
            timeout=30,
            environment=environment,
        )
        try:
            observed_sha, parents, observed_tree = resolved.stdout.splitlines()
        except ValueError:
            raise WorkerError(
                "candidate_fetch_mismatch", "fetched candidate metadata is not exact"
            ) from None
        if (
            observed_sha.lower() != prospective_sha
            or parents.split() != [target_sha, head_sha]
            or observed_tree.lower() != prospective_tree_sha
        ):
            raise WorkerError("candidate_fetch_mismatch", "fetched candidate SHA is not exact")


def _trusted_https_remote(value: str) -> str:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except (TypeError, ValueError):
        raise ValueError("candidate remote must be an exact HTTPS Git URL") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or not parsed.path.startswith("/")
        or not parsed.path.endswith(".git")
        or parsed.query
        or parsed.fragment
        or parsed.hostname != parsed.hostname.lower()
    ):
        raise ValueError("candidate remote must be an exact HTTPS Git URL")
    return value


def _trusted_git_executable(value: Path) -> str:
    """Accept only an explicit canonical system/operator Git executable.

    Deployment additionally binds the file digest before constructing a worker;
    this local check prevents a later PATH lookup or a symlink retarget.
    """

    if not isinstance(value, Path) or not value.is_absolute():
        raise ValueError("Git executable must be an explicit absolute path")
    try:
        resolved = value.resolve(strict=True)
        metadata = value.lstat()
    except OSError as exc:
        raise ValueError("Git executable is unavailable") from exc
    if (
        resolved != value
        or not value.is_file()
        or metadata.st_mode & 0o022
        or not metadata.st_mode & 0o111
    ):
        raise ValueError("Git executable is not a canonical reviewed executable")
    return str(value)


def _local_git_environment(environment: Mapping[str, str]) -> dict[str, str]:
    allowed = set(_FIXED_REMOTE_GIT_ENVIRONMENT)
    allowed.discard("GIT_TERMINAL_PROMPT")
    return {key: value for key, value in environment.items() if key in allowed}


def _remote_git_environment(environment: Mapping[str, str] | None) -> dict[str, str]:
    result = dict(_FIXED_REMOTE_GIT_ENVIRONMENT)
    total_bytes = 0
    allowed_git = {
        "GIT_ASKPASS",
        "GIT_ASKPASS_REQUIRE",
        *result,
    }
    for key, value in dict(environment or {}).items():
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
            or not isinstance(value, str)
            or "\0" in value
            or "\n" in value
        ):
            raise ValueError("Git credential environment is malformed")
        upper = key.upper()
        if (
            upper.startswith(("LD_", "DYLD_", "PYTHON", "RUBY", "PERL"))
            or upper in {"BASH_ENV", "CDPATH", "ENV", "SHELLOPTS", "ZDOTDIR"}
            or (upper.startswith("GIT_") and upper not in allowed_git)
        ):
            raise ValueError("Git credential environment contains an unsafe override")
        if upper in _FIXED_REMOTE_GIT_ENVIRONMENT:
            if value != _FIXED_REMOTE_GIT_ENVIRONMENT[upper]:
                raise ValueError("Git security environment cannot be overridden")
        elif upper == "GIT_ASKPASS":
            if not Path(value).is_absolute():
                raise ValueError("GIT_ASKPASS must be an absolute executable path")
            result[upper] = value
        elif upper == "GIT_ASKPASS_REQUIRE":
            if value != "force":
                raise ValueError("GIT_ASKPASS_REQUIRE must be force")
            result[upper] = value
        else:
            result[key] = value
        total_bytes += len(key.encode()) + len(value.encode())
        if total_bytes > 65_536:
            raise ValueError("Git credential environment exceeds its bound")
    if "GIT_ASKPASS" in result and result.get("GIT_ASKPASS_REQUIRE") != "force":
        raise ValueError("GIT_ASKPASS requires fail-closed force mode")
    return result


@dataclass(frozen=True)
class WorkerRunResult:
    status: str
    assignment_id: str | None = None
    operation: str | None = None
    data: Mapping[str, Any] | None = None


class WorkerController:
    """Execute at most one service-selected assignment per :meth:`run_once`."""

    def __init__(
        self,
        polling_backend: CoordinationBackend,
        scoped_backend_factory: ScopedBackendFactory,
        adapter: WorkerAdapter,
        *,
        session_id: str,
        agent_principal_id: str,
        role: str,
        request_id_factory: RequestIDFactory | None = None,
        isolated_runner: IsolatedRunner | None = None,
        verification_plan: VerificationPlan | None = None,
        submission_fetcher: SubmissionFetcher | None = None,
        candidate_fetcher: CandidateFetcher | None = None,
        allow_preloaded_repository: bool = False,
        rollback_executor: RollbackExecutor | None = None,
        rollback_claim_lease_seconds: int = 900,
        heartbeat_interval_seconds: int = 60,
        worker_attestor: HMACWorkerAttestor | None = None,
        repository_guard: Callable[[], None] | None = None,
    ) -> None:
        if (
            not session_id
            or not agent_principal_id
            or role
            not in {
                "correctness",
                "security",
                "adjudicator",
                "integration",
                "monitor",
                "rollback",
            }
        ):
            raise ValueError("worker identity and canonical role are required")
        if (isolated_runner is None) != (verification_plan is None):
            raise ValueError("isolated runner and verification plan must be configured together")
        if not 1 <= heartbeat_interval_seconds <= 240:
            raise ValueError("heartbeat interval must be between 1 and 240 seconds")
        if isolated_runner is not None and isolated_runner.image != verification_plan.image_digest:
            raise ValueError("verification plan image does not match the pinned runner")
        if not allow_preloaded_repository and submission_fetcher is None:
            raise ValueError("a trusted submission fetcher is required")
        if (
            role in {"correctness", "security", "integration"}
            and not allow_preloaded_repository
            and candidate_fetcher is None
        ):
            raise ValueError("a trusted merge-candidate fetcher is required")
        if role == "rollback" and rollback_executor is None:
            raise ValueError("a trusted rollback executor is required")
        if not 60 <= rollback_claim_lease_seconds <= 3600:
            raise ValueError("rollback claim lease must be between 60 and 3600 seconds")
        self._polling = polling_backend
        self._scoped_factory = scoped_backend_factory
        self._adapter = adapter
        self._session_id = session_id
        self._agent_principal_id = agent_principal_id
        self._role = role
        self._request_id = request_id_factory or (
            lambda operation, assignment: f"worker:{operation}:{assignment}"
        )
        self._isolated_runner = isolated_runner
        self._verification_plan = verification_plan
        self._submission_fetcher = submission_fetcher
        self._candidate_fetcher = candidate_fetcher
        self._rollback_executor = rollback_executor
        self._rollback_claim_lease_seconds = rollback_claim_lease_seconds
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        self._worker_attestor = worker_attestor
        self._repository_guard = repository_guard or (lambda: None)

    def run_once(self, *, delivery: Mapping[str, Any] | None = None) -> WorkerRunResult:
        if delivery is None:
            return self._run_once()
        selector = {"delivery_id": delivery.get("delivery_id"),
                    "delivery_signature": delivery.get("signature")}
        if any(not isinstance(value, str) or not value or len(value) > 512
               for value in selector.values()):
            raise WorkerError("invalid_assignment_delivery", "delivery selector is malformed")
        try:
            result = self._run_once(selector=selector)
        except Exception:
            # A mutation may have durably completed/terminalized the stage even
            # if its response was lost. Only a fresh exact resolution permits ACK.
            try:
                resolved = self._delivery_resolution(selector)
            except Exception:
                resolved = False
            if not resolved:
                raise
            return WorkerRunResult(status="completed", operation="delivery_resolved")
        if not self._delivery_resolution(selector):
            raise WorkerError("assignment_work_pending", "delivery work is still actionable")
        return result

    def _delivery_resolution(self, selector: Mapping[str, Any]) -> bool:
        response = _success(self._polling.assignment_next({
            "session_id": self._session_id, "role": self._role,
            "include_accepted": True, "resume_merge": True,
            "request_id": self._request_id("delivery_resolution", str(selector["delivery_id"])),
            **selector,
        }), "assignment_next")
        resolution = response.get("delivery_resolution")
        return (isinstance(resolution, Mapping)
                and resolution.get("delivery_id") == selector["delivery_id"]
                and isinstance(resolution.get("obligation_id"), str)
                and resolution.get("outcome") == "no_longer_actionable")

    def _run_once(self, *, selector: Mapping[str, Any] | None = None) -> WorkerRunResult:
        self._repository_guard()
        next_id = self._request_id("assignment_next", self._agent_principal_id)
        pending = self._polling.assignment_next(
            {
                "session_id": self._session_id,
                "role": self._role,
                # An accepted assignment is still returned to its exact actor so
                # a crashed worker can replay assignment_accept and recover its
                # bounded single-assignment credential.
                "include_accepted": True,
                "resume_merge": True,
                "request_id": next_id,
                **(selector or {}),
            }
        )
        if selector is None and _error_code(pending) == "assignment_not_found":
            return WorkerRunResult(status="idle")
        pending = _success(pending, "assignment_next")
        if selector is not None and "delivery_resolution" in pending:
            if self._delivery_resolution(selector):
                return WorkerRunResult(status="completed", operation="delivery_resolved")
            raise WorkerError("invalid_assignment_delivery", "service returned an invalid resolution")
        assignment, bundle = _validated_assignment(
            pending, agent_principal_id=self._agent_principal_id, role=self._role
        )
        assignment_id = str(assignment["assignment_id"])
        submission_id = str(assignment["submission_id"])

        # A protocol upgrade changes the request fingerprint. Existing workers
        # upgrade through a new session, with the usual dead-session rebind.
        accept_id = self._request_id("assignment_accept_v2", assignment_id)
        accepted = _success(
            self._polling.assignment_accept(
                {
                    "submission_id": submission_id,
                    "assignment_id": assignment_id,
                    "resume_merge": True,
                    "session_id": self._session_id,
                    "request_id": accept_id,
                    "idempotency_key": accept_id,
                    **(selector or {}),
                }
            ),
            "assignment_accept",
        )
        accepted_assignment, accepted_bundle = _validated_assignment(
            accepted, agent_principal_id=self._agent_principal_id, role=self._role
        )
        if _canonical_hash(bundle) != _canonical_hash(accepted_bundle):
            raise WorkerError("input_bundle_changed", "assignment input changed during acceptance")
        credential = accepted.pop("credential", None)
        if not isinstance(credential, str) or not credential:
            raise WorkerError(
                "scoped_credential_missing", "assignment acceptance returned no credential"
            )
        try:
            scoped_backend = self._scoped_factory(credential)
        finally:
            credential = ""
            del credential

        with _HeartbeatLease(
            self._polling,
            session_id=self._session_id,
            assignment_id=assignment_id,
            interval_seconds=self._heartbeat_interval_seconds,
            maintain_delivery_poll=selector is not None,
        ) as heartbeat:
            work = accepted.get("work")
            if (
                not isinstance(work, Mapping)
                or not isinstance(work.get("operation"), str)
                or work["operation"] not in {"evaluate", "record_merge"}
            ):
                raise WorkerError("invalid_assignment_work", "unsupported assignment work stage")
            if work["operation"] == "record_merge":
                authorization = work.get("authorization")
                checkout = accepted_bundle["checkout"]
                if (
                    accepted_assignment.get("purpose") != "integration"
                    or not isinstance(authorization, Mapping)
                    or set(work) != {"operation", "authorization"}
                    or not isinstance(authorization.get("authorization_id"), str)
                    or not authorization["authorization_id"]
                    or authorization.get("integration_assignment_id") != assignment_id
                    or authorization.get("submission_id") != submission_id
                    or authorization.get("head_sha") != checkout["head_sha"]
                    or authorization.get("target_sha") != checkout["target_sha"]
                ):
                    raise WorkerError("invalid_assignment_work", "merge resume binding is invalid")
                heartbeat.check()
                self._repository_guard()
                result = self._mutation(
                    scoped_backend, "record_merge", assignment_id,
                    {
                        "submission_id": submission_id,
                        "assignment_id": assignment_id,
                        "session_id": self._session_id,
                        "authorization_id": authorization["authorization_id"],
                    },
                )
                self._repository_guard()
                return WorkerRunResult(
                    status="completed", assignment_id=assignment_id,
                    operation="record_merge", data=_public_result(result),
                )
            if set(work) != {"operation"}:
                raise WorkerError("invalid_assignment_work", "unexpected evaluation work fields")
            if self._submission_fetcher is not None:
                self._repository_guard()
                self._submission_fetcher(accepted_assignment, accepted_bundle)
                self._repository_guard()
                heartbeat.check()
            merge_candidate = None
            if accepted_assignment.get("purpose") == "integration":
                merge_candidate = self._prepare_merge_candidate(
                    scoped_backend, accepted_assignment, accepted_bundle
                )
                if self._candidate_fetcher is not None:
                    assert self._verification_plan is not None
                    self._repository_guard()
                    self._candidate_fetcher(self._verification_plan.repository, merge_candidate)
                    self._repository_guard()
            self._repository_guard()
            verification = self._run_isolated_verification(
                accepted_assignment,
                accepted_bundle,
                commit_sha=(
                    str(merge_candidate["prospective_merge_sha"])
                    if merge_candidate is not None
                    else None
                ),
            )
            self._repository_guard()
            heartbeat.check()
            adapter_verification = (
                None
                if verification is None
                else RunnerResult(
                    passed=verification.passed,
                    exit_code=verification.exit_code,
                    output="",
                    timed_out=verification.timed_out,
                    output_sha256=verification.output_sha256,
                    commit_sha=verification.commit_sha,
                )
            )
            context = WorkerContext(
                assignment=accepted_assignment,
                input_bundle=accepted_bundle,
                isolated_verification=adapter_verification,
                merge_candidate=merge_candidate,
            )
            decision = self._adapter.evaluate(context)
            self._repository_guard()
            _reject_sensitive(decision)
            heartbeat.check()
            self._repository_guard()
            operation, result = self._record(
                scoped_backend,
                accepted_assignment,
                accepted_bundle,
                decision,
                verification,
                defer_merge=selector is not None,
            )
            self._repository_guard()
        return WorkerRunResult(
            status="completed",
            assignment_id=assignment_id,
            operation=operation,
            data=_public_result(result),
        )

    def _run_isolated_verification(
        self,
        assignment: Mapping[str, Any],
        bundle: Mapping[str, Any],
        *,
        commit_sha: str | None = None,
    ) -> RunnerResult | None:
        diff = bundle.get("diff")
        high_risk = isinstance(diff, Mapping) and diff.get("risk_tier") == "security_governance"
        required = assignment.get("purpose") == "integration" or (
            high_risk and assignment.get("role") in {"correctness", "security"}
        )
        if not required and self._isolated_runner is None:
            return None
        if self._isolated_runner is None or self._verification_plan is None:
            raise WorkerError(
                "isolated_verification_required",
                "assignment requires a provisioned isolated verification plan",
            )
        checkout = bundle.get("checkout")
        head_sha = checkout.get("head_sha") if isinstance(checkout, Mapping) else None
        exact_sha = commit_sha or head_sha
        if not isinstance(exact_sha, str) or not _FULL_SHA.fullmatch(exact_sha):
            raise WorkerError("invalid_input_bundle", "assignment checkout is incomplete")
        result = self._isolated_runner.verify_commit(
            self._verification_plan.repository,
            exact_sha,
            self._verification_plan.command,
            timeout_seconds=self._verification_plan.timeout_seconds,
        )
        if not result.passed or result.commit_sha != exact_sha:
            raise WorkerError(
                "isolated_verification_failed", "exact assignment verification failed closed"
            )
        return result

    def _prepare_merge_candidate(
        self,
        backend: CoordinationBackend,
        assignment: Mapping[str, Any],
        bundle: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        checkout = bundle.get("checkout")
        if not isinstance(checkout, Mapping):
            raise WorkerError("invalid_input_bundle", "assignment checkout is incomplete")
        assignment_id = str(assignment["assignment_id"])
        prepared = self._mutation(
            backend,
            "authorize_merge",
            assignment_id,
            {
                "submission_id": str(assignment["submission_id"]),
                "assignment_id": assignment_id,
                "session_id": self._session_id,
                "head_sha": checkout.get("head_sha"),
                "target_sha": checkout.get("target_sha"),
            },
            request_scope="prepare_merge_candidate",
        )
        candidate = prepared.get("candidate")
        required = {
            "candidate_id",
            "repository_id",
            "target_branch",
            "head_sha",
            "target_sha",
            "prospective_merge_sha",
            "prospective_tree_sha",
            "staging_ref",
            "checks",
            "evidence",
            "check_app_ids",
            "check_results",
        }
        check_app_ids = candidate.get("check_app_ids") if isinstance(candidate, Mapping) else None
        check_results = candidate.get("check_results") if isinstance(candidate, Mapping) else None
        normalized_apps = (
            tuple(tuple(item) for item in check_app_ids)
            if isinstance(check_app_ids, (list, tuple))
            and all(
                isinstance(item, (list, tuple))
                and len(item) == 2
                and all(isinstance(value, str) and value for value in item)
                for item in check_app_ids
            )
            else ()
        )
        normalized_results = (
            tuple(tuple(item) for item in check_results)
            if isinstance(check_results, (list, tuple))
            and all(
                isinstance(item, (list, tuple))
                and len(item) == 4
                and all(isinstance(value, str) and value for value in item)
                for item in check_results
            )
            else ()
        )
        if (
            prepared.get("verification_required") is not True
            or not isinstance(candidate, Mapping)
            or set(candidate) != required
            or candidate.get("candidate_id") != assignment_id
            or candidate.get("head_sha") != checkout.get("head_sha")
            or candidate.get("target_sha") != checkout.get("target_sha")
            or candidate.get("target_branch") != checkout.get("target_branch")
            or not isinstance(candidate.get("prospective_merge_sha"), str)
            or not _FULL_SHA.fullmatch(str(candidate["prospective_merge_sha"]))
            or not normalized_apps
            or len(normalized_apps) != len(set(normalized_apps))
            # Construction precedes verification. An empty result list grants
            # no CI approval; the service verifies current checks at authorization.
            or not isinstance(check_results, (list, tuple))
            or (bool(check_results) and not normalized_results)
            or len(normalized_results) != len(set(normalized_results))
            or (bool(normalized_results) and {item[:2] for item in normalized_results} != set(normalized_apps))
            or any(
                item[2] != candidate.get("prospective_merge_sha") or item[3] != "success"
                for item in normalized_results
            )
            or set(candidate.get("checks", ())) != {item[0] for item in normalized_apps}
        ):
            raise WorkerError("invalid_merge_candidate", "service merge candidate is malformed")
        return json.loads(json.dumps(candidate, sort_keys=True))

    def _record(
        self,
        backend: CoordinationBackend,
        assignment: Mapping[str, Any],
        bundle: Mapping[str, Any],
        decision: WorkerDecision,
        verification: RunnerResult | None,
        *,
        defer_merge: bool = False,
    ) -> tuple[str, Mapping[str, Any]]:
        purpose = str(assignment["purpose"])
        submission_id = str(assignment["submission_id"])
        assignment_id = str(assignment["assignment_id"])
        checkout = bundle["checkout"]
        assert isinstance(checkout, Mapping)
        common = {
            "submission_id": submission_id,
            "assignment_id": assignment_id,
            "session_id": self._session_id,
        }

        if purpose in _REVIEW_PURPOSES and isinstance(decision, ReviewDecision):
            if self._role not in {"correctness", "security"} or decision.verdict not in {
                "approve",
                "reject",
            }:
                raise WorkerError("invalid_worker_decision", "review decision is not role-valid")
            runner_checks, runner_evidence = _runner_attestation(verification)
            payload = {
                **common,
                "head_sha": checkout["head_sha"],
                "verdict": decision.verdict,
                "findings": [dict(item) for item in decision.findings],
                "checks": [*decision.checks, *runner_checks],
                "review_evidence": [*decision.evidence, *runner_evidence],
                "limitations": list(decision.limitations),
                "escalation_reasons": list(decision.escalation_reasons),
            }
            if decision.escalation_reasons:
                return "record_review", self._mutation(
                    backend, "record_review", assignment_id, payload
                )
            goal_acknowledgement = self._goal_review_acknowledgement(bundle, decision)
            if goal_acknowledgement is not None:
                payload["goal_acknowledgement"] = goal_acknowledgement
            if verification is not None:
                payload["worker_verification"] = self._signed_worker_verification(
                    verification,
                    accepted_bundle=bundle,
                    submission_id=submission_id,
                    assignment_id=assignment_id,
                    candidate_id=assignment_id,
                )
            return "record_review", self._mutation(backend, "record_review", assignment_id, payload)

        if purpose == "adjudication" and isinstance(decision, AdjudicationResult):
            if (
                self._role != "adjudicator"
                or not decision.decisions
                or not set(decision.decisions.values()) <= {"sustain", "dismiss"}
            ):
                raise WorkerError(
                    "invalid_worker_decision", "adjudication decision is not role-valid"
                )
            payload = {
                **common,
                "action": "record",
                "head_sha": checkout["head_sha"],
                "decisions": dict(decision.decisions),
            }
            return "adjudicate", self._mutation(backend, "adjudicate", assignment_id, payload)

        if purpose == "integration" and isinstance(decision, IntegrationDecision):
            if self._role not in {"correctness", "security", "integration"}:
                raise WorkerError(
                    "invalid_worker_decision", "integration decision is not role-valid"
                )
            worker_verification = self._signed_worker_verification(
                verification,
                accepted_bundle=bundle,
                submission_id=submission_id,
                assignment_id=assignment_id,
                candidate_id=assignment_id,
            )
            authorized = self._mutation(
                backend,
                "authorize_merge",
                assignment_id,
                {
                    **common,
                    "head_sha": checkout["head_sha"],
                    "target_sha": checkout["target_sha"],
                    "approved": decision.approved,
                    "worker_verification": worker_verification,
                },
            )
            authorization = authorized.get("authorization")
            if not isinstance(authorization, Mapping):
                raise WorkerError(
                    "merge_authorization_missing", "integration returned no authorization"
                )
            authorization_id = authorization.get("authorization_id")
            if not isinstance(authorization_id, str) or not authorization_id:
                raise WorkerError(
                    "merge_authorization_missing", "integration authorization is malformed"
                )
            if defer_merge:
                return "authorize_merge", authorized
            merged = self._mutation(
                backend,
                "record_merge",
                assignment_id,
                {
                    **common,
                    "authorization_id": authorization_id,
                },
            )
            return "record_merge", merged

        if purpose == "monitor" and isinstance(decision, MonitorDecision):
            if self._role != "monitor" or decision.signal not in {
                "healthy",
                "required_ci_failure",
                "protected_branch_integrity_failure",
                "deployment_health_threshold",
            }:
                raise WorkerError("invalid_worker_decision", "monitor decision is not role-valid")
            return "authorize_revert", self._mutation(
                backend,
                "authorize_revert",
                assignment_id,
                {
                    **common,
                    "signal": decision.signal,
                },
            )

        if purpose == "rollback" and isinstance(decision, RollbackProposalDecision):
            if self._role != "rollback" or self._rollback_executor is None:
                raise WorkerError("invalid_worker_decision", "rollback decision is not role-valid")
            reason = decision.reason
            if (
                not isinstance(reason, str)
                or reason != reason.strip()
                or not 1 <= len(reason) <= 500
                or any(ord(character) < 0x20 for character in reason)
            ):
                raise WorkerError("invalid_worker_decision", "rollback reason is invalid")
            task = bundle.get("task")
            diff = bundle.get("diff")
            policy = bundle.get("policy")
            workflow = bundle.get("workflow")
            merge = workflow.get("merge") if isinstance(workflow, Mapping) else None
            paths = diff.get("changed_paths") if isinstance(diff, Mapping) else None
            if (
                not isinstance(task, Mapping)
                or not isinstance(policy, Mapping)
                or not isinstance(merge, Mapping)
                or not isinstance(paths, list)
                or not paths
                or len(paths) != len(set(paths))
                or not all(isinstance(path, str) and path for path in paths)
                or not isinstance(task.get("organization_id"), str)
                or not isinstance(task.get("repository_id"), str)
                or not isinstance(task.get("task_id"), str)
                or not isinstance(policy.get("version"), str)
                or not isinstance(merge.get("merge_id"), str)
                or not isinstance(merge.get("merge_commit_sha"), str)
            ):
                raise WorkerError("invalid_input_bundle", "rollback input is incomplete")
            rollback_task = f"revert:{task['task_id']}"
            claim_response = self._mutation(
                backend,
                "claim",
                assignment_id,
                {
                    "project_id": task["repository_id"],
                    "task_id": rollback_task,
                    "session_id": self._session_id,
                    "paths": list(paths),
                    "lease_seconds": self._rollback_claim_lease_seconds,
                },
                request_scope="rollback_claim",
            )
            claim = claim_response.get("claim")
            if not isinstance(claim, Mapping):
                raise WorkerError("rollback_claim_invalid", "rollback claim is malformed")
            fencing_token = claim.get("fencing_token")
            claim_paths = claim.get("paths")
            if (
                not isinstance(fencing_token, int)
                or isinstance(fencing_token, bool)
                or fencing_token <= 0
                or claim.get("task_id") != rollback_task
                or not isinstance(claim_paths, list)
                or not all(isinstance(path, str) for path in claim_paths)
                or sorted(claim_paths) != sorted(paths)
            ):
                raise WorkerError("rollback_claim_invalid", "rollback claim is not exact")
            write_authorization = self._mutation(
                backend,
                "authorize_write",
                assignment_id,
                {
                    "project_id": task["repository_id"],
                    "task_id": rollback_task,
                    "session_id": self._session_id,
                    "fencing_token": fencing_token,
                    "paths": list(paths),
                },
                request_scope="rollback_authorize_write",
            )
            if write_authorization.get("authorized") is not True:
                raise WorkerError(
                    "rollback_write_denied", "rollback write authority was not granted"
                )
            try:
                execution = self._rollback_executor.execute(
                    assignment=assignment,
                    input_bundle=bundle,
                    reason=reason,
                )
            except WorkerError:
                raise
            except Exception as exc:
                code = getattr(exc, "code", "rollback_execution_failed")
                raise WorkerError(str(code), "trusted rollback execution failed closed") from exc
            self._validate_rollback_execution(
                execution,
                expected_paths=tuple(sorted(paths)),
                merge_sha=str(merge["merge_commit_sha"]),
                target_branch=str(checkout["target_branch"]),
                assignment_id=assignment_id,
            )
            _reject_sensitive(execution.verification_evidence)
            handoff_response = self._mutation(
                backend,
                "create_handoff",
                assignment_id,
                {
                    "project_id": task["repository_id"],
                    "task_id": rollback_task,
                    "session_id": self._session_id,
                    "fencing_token": fencing_token,
                    "commit_sha": execution.head_sha,
                    "summary": f"Governed revert of {merge['merge_id']}",
                    "changed_paths": list(execution.paths),
                    "verification": dict(execution.verification_evidence),
                },
                request_scope="rollback_handoff",
            )
            handoff = handoff_response.get("handoff")
            handoff_id = handoff.get("handoff_id") if isinstance(handoff, Mapping) else None
            if not isinstance(handoff_id, str) or not handoff_id:
                raise WorkerError("rollback_handoff_invalid", "rollback handoff is malformed")
            return "submit_change", self._mutation(
                backend,
                "submit_change",
                assignment_id,
                {
                    **common,
                    "organization_id": task.get("organization_id"),
                    "project_id": task["repository_id"],
                    "task_id": rollback_task,
                    "handoff_id": handoff_id,
                    "fencing_token": fencing_token,
                    "head_sha": execution.head_sha,
                    "base_sha": execution.base_sha,
                    "target_branch": execution.target_branch,
                    "target_sha": execution.target_sha,
                    "policy_version": policy["version"],
                    "revert_of_submission_id": submission_id,
                    "merge_id": merge["merge_id"],
                    "reason": reason,
                },
                request_scope="submit_governed_revert",
            )

        raise WorkerError(
            "invalid_worker_decision", "adapter result does not match assignment purpose"
        )

    @staticmethod
    def _goal_review_acknowledgement(
        bundle: Mapping[str, Any], decision: ReviewDecision
    ) -> Mapping[str, str] | None:
        goal = bundle.get("goal_contract")
        required_ci = bundle.get("required_ci")
        checkout = bundle.get("checkout")
        policy = bundle.get("policy")
        if not isinstance(goal, Mapping) or goal.get("value") is None:
            if decision.goal_attestation is not None:
                raise WorkerError(
                    "invalid_worker_decision",
                    "legacy review cannot attest an autonomous goal",
                )
            return None
        if not all(isinstance(value, Mapping) for value in (required_ci, checkout, policy)):
            raise WorkerError("invalid_input_bundle", "goal acknowledgement input is incomplete")
        assert isinstance(required_ci, Mapping)
        assert isinstance(checkout, Mapping)
        assert isinstance(policy, Mapping)
        expected = {
            "goal_sha256": goal.get("sha256"),
            "reviewed_sha": checkout.get("head_sha"),
            "verdict": "PASS" if decision.verdict == "approve" else "NEEDS_CHANGES",
            "reviewer_system_policy_version": REVIEWER_SYSTEM_POLICY_VERSION,
            "reviewer_system_policy_sha256": REVIEWER_SYSTEM_POLICY_SHA256,
        }
        if not isinstance(decision.goal_attestation, Mapping) or dict(
            decision.goal_attestation
        ) != expected:
            raise WorkerError(
                "invalid_worker_decision",
                "reviewer omitted or contradicted the exact goal attestation",
            )
        acknowledgement = {
            **expected,
            "policy_version": policy.get("version"),
            "policy_commit": policy.get("commit"),
            "policy_hash": policy.get("hash"),
            "required_ci_sha256": required_ci.get("sha256"),
        }
        if not all(isinstance(value, str) and value for value in acknowledgement.values()):
            raise WorkerError("invalid_input_bundle", "goal acknowledgement input is incomplete")
        return acknowledgement  # type: ignore[return-value]

    @staticmethod
    def _validate_rollback_execution(
        execution: RollbackExecution,
        *,
        expected_paths: tuple[str, ...],
        merge_sha: str,
        target_branch: str,
        assignment_id: str,
    ) -> None:
        if (
            not isinstance(execution, RollbackExecution)
            or not _FULL_SHA.fullmatch(execution.head_sha)
            or execution.head_sha == merge_sha
            or execution.base_sha != merge_sha
            or execution.target_sha != merge_sha
            or execution.target_branch != target_branch
            or execution.paths != expected_paths
            or execution.published_ref != f"refs/heads/agentic-revert/{assignment_id}"
            or not isinstance(execution.verification_evidence, Mapping)
        ):
            raise WorkerError("rollback_execution_mismatch", "trusted rollback result is not exact")

    def _signed_worker_verification(
        self,
        verification: RunnerResult | None,
        *,
        accepted_bundle: Mapping[str, Any],
        submission_id: str,
        assignment_id: str,
        candidate_id: str,
    ) -> Mapping[str, Any]:
        if self._worker_attestor is None:
            raise WorkerError(
                "worker_attestor_required",
                "isolated verification requires a controller-held attestation signer",
            )
        task = accepted_bundle.get("task")
        if not isinstance(task, Mapping) or not isinstance(task.get("repository_id"), str):
            raise WorkerError("invalid_input_bundle", "assignment task binding is incomplete")
        return self._worker_attestor.sign(
            _worker_verification(verification, self._verification_plan),
            WorkerAttestationBinding(
                project_id=str(task["repository_id"]),
                submission_id=submission_id,
                assignment_id=assignment_id,
                candidate_id=candidate_id,
                agent_principal_id=self._agent_principal_id,
            ),
        )

    def _mutation(
        self,
        backend: CoordinationBackend,
        operation: str,
        assignment_id: str,
        payload: Mapping[str, Any],
        *,
        request_scope: str | None = None,
    ) -> Mapping[str, Any]:
        request_id = self._request_id(request_scope or operation, assignment_id)
        request = {**payload, "request_id": request_id, "idempotency_key": request_id}
        return _success(getattr(backend, operation)(request), operation)


class _HeartbeatLease:
    """Keep the authenticated service session live while one worker is busy."""

    def __init__(
        self,
        backend: CoordinationBackend,
        *,
        session_id: str,
        assignment_id: str,
        interval_seconds: int,
        maintain_delivery_poll: bool = False,
    ) -> None:
        self._backend = backend
        self._session_id = session_id
        self._assignment_id = assignment_id
        self._interval_seconds = interval_seconds
        self._maintain_delivery_poll = maintain_delivery_poll
        self._stop = threading.Event()
        self._failure: WorkerError | None = None
        self._thread = threading.Thread(
            target=self._loop,
            name=f"agentic-heartbeat-{assignment_id}",
            daemon=True,
        )

    def __enter__(self) -> "_HeartbeatLease":
        self._beat()
        self._thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self._stop.set()
        self._thread.join(timeout=min(5, self._interval_seconds + 1))
        if exc_type is None:
            self.check()

    def check(self) -> None:
        if self._failure is not None:
            raise self._failure

    def _loop(self) -> None:
        while not self._stop.wait(self._interval_seconds):
            try:
                self._beat()
            except Exception as exc:
                self._failure = (exc if isinstance(exc, WorkerError) else
                                 WorkerError("session_lease_failed", "worker lease refresh failed"))
                self._stop.set()
                return

    def _beat(self) -> None:
        request_id = f"worker:heartbeat:{self._assignment_id}:{uuid4()}"
        _success(
            self._backend.heartbeat(
                {
                    "session_id": self._session_id,
                    "request_id": request_id,
                    "idempotency_key": request_id,
                }
            ),
            "heartbeat",
        )
        if self._maintain_delivery_poll:
            _success(self._backend.read_deliveries({
                "session_id": self._session_id,
                "request_id": f"worker:delivery-lease:{uuid4()}",
                "assignment_delivery": True, "limit": 1,
            }), "read_deliveries")


def _validated_assignment(
    response: Mapping[str, Any], *, agent_principal_id: str, role: str
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    assignment = response.get("assignment")
    bundle = response.get("input_bundle")
    if not isinstance(assignment, Mapping) or not isinstance(bundle, Mapping):
        raise WorkerError("invalid_assignment", "service returned no immutable assignment input")
    identity = assignment.get("identity")
    if (
        not isinstance(identity, Mapping)
        or identity.get("principal_id") != agent_principal_id
        or assignment.get("role") != role
    ):
        raise WorkerError("assignment_identity_mismatch", "assignment belongs to another worker")
    expected_hash = assignment.get("input_bundle_hash")
    if not isinstance(expected_hash, str) or _canonical_hash(bundle) != expected_hash:
        raise WorkerError("input_bundle_integrity_failure", "assignment input hash is invalid")
    bundle_assignment = bundle.get("assignment")
    if not isinstance(bundle_assignment, Mapping) or any(
        bundle_assignment.get(field) != assignment.get(field)
        for field in ("assignment_id", "submission_id", "review_round", "role", "purpose")
    ):
        raise WorkerError("input_bundle_binding_mismatch", "assignment input binding is invalid")
    return dict(assignment), json.loads(json.dumps(bundle, sort_keys=True))


def _canonical_hash(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _success(response: Mapping[str, Any], operation: str) -> Mapping[str, Any]:
    if not isinstance(response, Mapping):
        raise WorkerError("invalid_service_response", f"{operation} returned a non-object")
    if response.get("ok") is not True:
        raise WorkerError(
            str(_error_code(response) or "worker_operation_failed"),
            f"{operation} failed closed",
        )
    return dict(response)


def _error_code(response: Mapping[str, Any]) -> str | None:
    if not isinstance(response, Mapping):
        return None
    error = response.get("error")
    code = error.get("code") if isinstance(error, Mapping) else None
    return code if isinstance(code, str) else None


def _runner_attestation(result: RunnerResult | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if result is None:
        return (), ()
    return (
        (f"isolated-commit:{result.commit_sha}",),
        (f"isolated-output-sha256:{result.output_sha256}",),
    )


def _worker_verification(
    result: RunnerResult | None, plan: VerificationPlan | None
) -> Mapping[str, Any]:
    if result is None or plan is None or result.commit_sha is None:
        raise WorkerError(
            "isolated_verification_required", "integration requires isolated verification"
        )
    return {
        "commit_sha": result.commit_sha,
        "image_digest": "sha256:" + plan.image_digest.rsplit("@sha256:", 1)[1],
        "command_sha256": _canonical_hash(list(plan.command)),
        "output_sha256": result.output_sha256,
        "exit_code": result.exit_code,
        "timed_out": result.timed_out,
    }


def _reject_sensitive(value: object) -> None:
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key).lower().replace("-", "_")
            if key in _SENSITIVE_KEYS or key.endswith(("_secret", "_password", "_token")):
                raise WorkerError(
                    "sensitive_worker_result", "worker result contains a prohibited field"
                )
            _reject_sensitive(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            _reject_sensitive(nested)
    elif hasattr(value, "__dict__"):
        _reject_sensitive(vars(value))


def _public_result(response: Mapping[str, Any]) -> Mapping[str, Any]:
    public = dict(response)
    public.pop("credential", None)
    return public


__all__ = [
    "AdjudicationResult",
    "GitCandidateFetcher",
    "GitSubmissionFetcher",
    "IntegrationDecision",
    "MonitorDecision",
    "ReviewDecision",
    "RollbackProposalDecision",
    "VerificationPlan",
    "WorkerAdapter",
    "WorkerContext",
    "WorkerController",
    "WorkerError",
    "WorkerRunResult",
]
