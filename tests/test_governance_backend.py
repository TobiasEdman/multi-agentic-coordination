from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from agentic_task.attestation import HMACWorkerAttestor, WorkerAttestationBinding
from agentic_task.approval import (
    AgentIdentity,
    ApprovalEngine,
    ApprovalError,
    Assignment,
    MonitorSignal,
    Role,
    WorkerRegistration,
)
from agentic_task.backend import CoordinationBackend
from agentic_task.coordination import InMemoryCoordinationBackend
from agentic_task.governance_backend import (
    GovernanceCoordinationBackend,
    IssuedAssignmentCredential,
    MergeCandidateRequest,
    MergeExecutionRequest,
    MergeExecutionResult,
    MonitorVerificationRequest,
    SubmissionVerificationRequest,
    VerifiedMergeCandidate,
    VerifiedMonitorSignal,
    VerifiedSubmissionEvidence,
)


PROJECT = "example-consumer-pilot"
REMOTE = "https://github.com/TobiasEdman/example-consumer"
HOST_ID = "1000000001"
SHA = {
    "base": "a" * 40,
    "head": "b" * 40,
    "head2": "6" * 40,
    "target": "c" * 40,
    "merge": "d" * 40,
    "revert_head": "e" * 40,
    "revert_merge": "f" * 40,
    "policy": "1" * 40,
}


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 21, 12, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += timedelta(seconds=seconds)


class Nonces:
    def __init__(self) -> None:
        self.count = 0

    def __call__(self) -> bytes:
        self.count += 1
        return self.count.to_bytes(32, "big")


class GatewayError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class FakeMergeGateway:
    def __init__(self) -> None:
        self.candidates: list[MergeCandidateRequest] = []
        self.merges: list[MergeExecutionRequest] = []
        self.fail_verify = False
        self.verify_error_code: str | None = None
        self.fail_merge = False
        self.raced_target: str | None = None
        self.monitor_requests: list[MonitorVerificationRequest] = []
        self.monitor_error_code: str | None = None
        self.monitor_mismatch = False
        self.monitor_evidence = ("required/ci failed on the exact merged SHA",)

    def construct_candidate(self, request: MergeCandidateRequest) -> VerifiedMergeCandidate:
        self.candidates.append(request)
        return VerifiedMergeCandidate(
            candidate_id=request.candidate_id,
            repository_id=request.repository_id,
            target_branch=request.target_branch,
            head_sha=request.head_sha,
            target_sha=request.target_sha,
            prospective_merge_sha=SHA["merge"],
            prospective_tree_sha="8" * 40,
            staging_ref=f"refs/heads/agentic-integration/{request.candidate_id}",
            checks=("required/ci",),
            evidence=(),
        )

    def verify_candidate(self, request: VerifiedMergeCandidate) -> VerifiedMergeCandidate:
        if self.verify_error_code is not None:
            raise GatewayError(self.verify_error_code)
        if self.fail_verify:
            raise RuntimeError("GitHub unavailable")
        return replace(
            request,
            evidence=("required/ci attached to prospective SHA and passed",),
        )

    def merge(self, request: MergeExecutionRequest) -> MergeExecutionResult:
        self.merges.append(request)
        if self.fail_merge:
            raise RuntimeError("GitHub unavailable")
        return MergeExecutionResult(
            observed_head_sha=request.head_sha,
            observed_target_sha=self.raced_target or request.target_sha,
            merge_commit_sha=request.prospective_merge_sha,
        )

    def verify_monitor_signal(self, request: MonitorVerificationRequest) -> VerifiedMonitorSignal:
        self.monitor_requests.append(request)
        if self.monitor_error_code is not None:
            raise GatewayError(self.monitor_error_code)
        return VerifiedMonitorSignal(
            organization_id=request.organization_id,
            project_id=request.project_id,
            submission_id=request.submission_id,
            merge_id=("merge-mismatch" if self.monitor_mismatch else request.merge_id),
            target_branch=request.target_branch,
            previous_target_sha=request.previous_target_sha,
            head_sha=request.head_sha,
            merge_commit_sha=request.merge_commit_sha,
            policy_version=request.policy_version,
            policy_commit=request.policy_commit,
            policy_hash=request.policy_hash,
            signal=request.claimed_signal,
            evidence=self.monitor_evidence,
        )


class FakeSubmissionVerifier:
    def __init__(self) -> None:
        self.requests: list[SubmissionVerificationRequest] = []
        self.fail = False
        self.error_code: str | None = None
        self.changed_paths = ("src/planner/core.py",)
        self.deterministic_checks_passed = True

    def verify_submission(
        self, request: SubmissionVerificationRequest
    ) -> VerifiedSubmissionEvidence:
        self.requests.append(request)
        if self.error_code is not None:
            raise GatewayError(self.error_code)
        if self.fail:
            raise RuntimeError("trusted verifier unavailable")
        evidence: dict[str, Any]
        if request.task_id.startswith("revert:"):
            evidence = {"results": {"revert_applies": True}}
        else:
            evidence = {
                "commands": ["pytest tests/test_planner.py"],
                "results": {"passed": 12, "failed": 0},
                "hashes": {"junit": "3" * 64},
                "metadata": {
                    "runner": "isolated",
                    "acceptance_criteria": ["planner tests pass", "no claim overlap"],
                },
            }
        return VerifiedSubmissionEvidence(
            organization_id=request.organization_id,
            repository_id=request.repository_id,
            task_id=request.task_id,
            target_branch=request.target_branch,
            head_sha=request.head_sha,
            base_sha=request.base_sha,
            target_sha=request.target_sha,
            policy_version=request.policy_version,
            changed_paths=self.changed_paths,
            deterministic_checks_passed=self.deterministic_checks_passed,
            verification_evidence=evidence,
        )


class Fixture:
    def __init__(self) -> None:
        self.clock = Clock()
        self.nonces = Nonces()
        roles = {
            "proposer": "proposer",
            "correct": "correctness",
            "correct-2": "correctness",
            "security": "security",
            "adjudicator": "adjudicator",
            "integration": "integration",
            "monitor": "monitor",
            "rollback": "rollback",
        }
        families = {
            "correct": "family-a",
            "correct-2": "family-c",
            "security": "family-b",
        }
        self.identities = {
            name: AgentIdentity(
                principal_id=f"agent-{name}",
                delegation_root_id=f"root-{name}",
                delegation_lineage=(),
                device_id=f"device-{name}",
                runtime="codex",
                model=f"model-{families.get(name, name)}",
                model_family=families.get(name, f"family-{name}"),
                session_id=f"session-{name}",
                credential_id=f"credential-{name}",
            )
            for name in roles
        }
        core = InMemoryCoordinationBackend(
            clock=self.clock,
            session_ttl_seconds=3600,
            max_lease_seconds=600,
        )
        assert core.register_repository(
            {
                "request_id": "register-repository",
                "project_id": PROJECT,
                "canonical_remote": REMOTE,
                "git_host_repository_id": HOST_ID,
            }
        )["ok"]
        for name, role in roles.items():
            identity = self.identities[name]
            assert core.register_clone(
                {
                    "request_id": f"register-clone-{name}",
                    "project_id": PROJECT,
                    "clone_id": f"clone-{name}",
                    "worktree_id": "main",
                    "device_id": identity.device_id,
                    "canonical_remote": REMOTE,
                }
            )["ok"]
            assert core.register_identity(
                {
                    "request_id": f"register-identity-{name}",
                    "agent_principal_id": identity.principal_id,
                    "human_principal_id": f"human-{name}",
                    "delegation_root_id": identity.delegation_root_id,
                    "device_id": identity.device_id,
                    "credential_id": identity.credential_id,
                    "roles": [role],
                    "project_ids": [PROJECT],
                }
            )["ok"]
            assert core.start_session(
                {
                    "request_id": f"start-{name}",
                    "session_id": identity.session_id,
                    "project_id": PROJECT,
                    "agent_principal_id": identity.principal_id,
                    "credential_id": identity.credential_id,
                    "clone_id": f"clone-{name}",
                    "worktree_id": "main",
                    "roles": [role],
                    "runtime": identity.runtime,
                    "model": identity.model,
                }
            )["ok"]
        workers = tuple(
            WorkerRegistration(
                worker_id=f"worker-{name}",
                identity=self.identities[name],
                roles=frozenset((Role(role),)),
                repository_ids=frozenset((PROJECT,)),
            )
            for name, role in roles.items()
            if name != "proposer"
        )
        approval = ApprovalEngine(
            workers,
            clock=self.clock,
            nonce_source=self.nonces,
            selection_secret=b"approval-selection-secret-0000000",
        )
        self.gateway = FakeMergeGateway()
        self.submission_verifier = FakeSubmissionVerifier()
        self.worker_attestor = HMACWorkerAttestor(
            b"worker-attestation-test-key-000000000000",
            producer_id="pilot-isolated-runner-v1",
            image_digest=f"sha256:{'7' * 64}",
            command_sha256="8" * 64,
        )
        self.issued_credentials = 0

        def issue(
            assignment: Assignment, actor: AgentIdentity, now: datetime
        ) -> IssuedAssignmentCredential:
            assert actor.principal_id == assignment.identity.principal_id
            self.issued_credentials += 1
            return IssuedAssignmentCredential(
                token=(f"assignment-token:{assignment.assignment_id}:{self.issued_credentials}"),
                credential_id=(f"scoped:{assignment.assignment_id}:{self.issued_credentials}"),
                expires_at=min(now + timedelta(minutes=5), assignment.expires_at),
            )

        self.issuer = issue
        self.backend = GovernanceCoordinationBackend(
            core,
            approval,
            principal_catalog={item.principal_id: item for item in self.identities.values()},
            clock=self.clock,
            assignment_credential_issuer=issue,
            submission_verification_gateway=self.submission_verifier,
            merge_gateway=self.gateway,
            monitor_signal_gateway=self.gateway,
            worker_attestation_verifier=self.worker_attestor,
        )

    def policy(self) -> dict[str, Any]:
        return {
            "project_id": PROJECT,
            "canonical_remote": REMOTE,
            "git_host_repository_id": HOST_ID,
            "service_identity": "governance-pilot-service",
            "target_branch": "main",
            "policy_version": "1",
            "policy_commit": SHA["policy"],
            "policy_hash": "2" * 64,
            "active": True,
            "protected_branch_verified": True,
            "registration_matches": True,
        }

    def actor(
        self,
        name: str,
        *,
        scoped_assignment: MappingLike | None = None,
        session_id: str | None = None,
        credential_id: str | None = None,
    ) -> dict[str, Any]:
        identity = self.identities[name]
        role = "correctness" if name.startswith("correct") else name
        if name == "adjudicator":
            role = "adjudicator"
        live_session_id = session_id or identity.session_id
        live_credential_id = credential_id or identity.credential_id
        scope: dict[str, str] = {}
        if scoped_assignment is not None:
            live_session_id = str(scoped_assignment["identity"]["session_id"])
            live_credential_id = str(scoped_assignment["identity"]["credential_id"])
            scope = {
                "credential_submission_id": str(scoped_assignment["submission_id"]),
                "credential_assignment_id": str(scoped_assignment["assignment_id"]),
            }
        actor = {
            "agent_principal_id": identity.principal_id,
            "delegation_root_id": identity.delegation_root_id,
            "session_id": live_session_id,
            "credential_id": live_credential_id,
            "human_principal_id": f"human-{name}",
            "roles": [role],
        }
        if scoped_assignment is not None:
            actor["submission_id"] = str(scoped_assignment["submission_id"])
            actor["assignment_id"] = str(scoped_assignment["assignment_id"])
        return {
            "organization_id": "pilot-org",
            "project_id": PROJECT,
            "agent_principal_id": identity.principal_id,
            "delegation_root_id": identity.delegation_root_id,
            "session_id": live_session_id,
            "credential_id": live_credential_id,
            "human_principal_id": f"human-{name}",
            **scope,
            "_authenticated_actor": actor,
            "_service_policy_evidence": self.policy(),
        }

    def handoff(
        self,
        name: str,
        task_id: str,
        head_sha: str,
        *,
        request_prefix: str = "ordinary",
        paths: tuple[str, ...] = ("src/planner/core.py",),
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        identity = self.identities[name]
        common = {
            "project_id": PROJECT,
            "session_id": identity.session_id,
            "credential_id": identity.credential_id,
        }
        claim = self.backend.claim(
            {
                **common,
                "request_id": f"{request_prefix}-claim",
                "task_id": task_id,
                "paths": list(paths),
                "lease_seconds": 60,
            }
        )
        assert claim["ok"], claim
        handoff = self.backend.create_handoff(
            {
                **common,
                "request_id": f"{request_prefix}-handoff",
                "task_id": task_id,
                "fencing_token": claim["claim"]["fencing_token"],
                "commit_sha": head_sha,
                "summary": "bounded planner change",
                "changed_paths": list(paths),
                "verification": {"command": "pytest", "result": "passed"},
            }
        )
        assert handoff["ok"], handoff
        return dict(claim["claim"]), dict(handoff["handoff"])

    def submit(
        self,
        *,
        request_id: str = "submit-ordinary",
        task_id: str = "task-1",
        head_sha: str = SHA["head"],
        actor_name: str = "proposer",
        handoff_paths: tuple[str, ...] = ("src/planner/core.py",),
        trusted_paths: tuple[str, ...] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        claim, handoff = self.handoff(
            actor_name,
            task_id,
            head_sha,
            request_prefix=request_id,
            paths=handoff_paths,
        )
        if trusted_paths is not None:
            self.submission_verifier.changed_paths = trusted_paths
        request = {
            **self.actor(actor_name),
            "request_id": request_id,
            "organization_id": "pilot-org",
            "task_id": task_id,
            "handoff_id": handoff["handoff_id"],
            "fencing_token": claim["fencing_token"],
            "head_sha": head_sha,
            "base_sha": SHA["base"],
            "target_branch": "main",
            "target_sha": SHA["target"],
            "policy_version": "1",
            "deterministic_checks_passed": True,
            "verification_evidence": {
                "commands": ["pytest tests/test_planner.py"],
                "results": {"passed": 12, "failed": 0},
                "hashes": {"junit": "3" * 64},
                "metadata": {
                    "runner": "isolated",
                    "acceptance_criteria": [
                        "planner tests pass",
                        "no claim overlap",
                    ],
                },
            },
            **(extra or {}),
        }
        response = dict(self.backend.submit_change(request))
        return request, response

    def accept(self, assignment: dict[str, Any], *, request_id: str) -> dict[str, Any]:
        principal = assignment["identity"]["principal_id"]
        name = str(principal).removeprefix("agent-")
        response = self.backend.assignment_accept(
            {
                **self.actor(name),
                "request_id": request_id,
                "submission_id": assignment["submission_id"],
                "assignment_id": assignment["assignment_id"],
            }
        )
        assert response["ok"], response
        assert response["credential"].startswith("assignment-token:")
        return dict(response["assignment"])


MappingLike = dict[str, Any]


def assert_error(response: MappingLike, code: str) -> None:
    assert response["ok"] is False, response
    assert response["error"]["code"] == code, response


def worker_verification_evidence(
    fixture: Fixture,
    submission_id: str,
    assignment_id: str,
    commit_sha: str = SHA["merge"],
    *,
    exit_code: int = 0,
    timed_out: bool = False,
    actor_name: str = "integration",
) -> dict[str, Any]:
    return fixture.worker_attestor.sign(
        {
            "commit_sha": commit_sha,
            "image_digest": f"sha256:{'7' * 64}",
            "command_sha256": "8" * 64,
            "output_sha256": "9" * 64,
            "exit_code": exit_code,
            "timed_out": timed_out,
        },
        WorkerAttestationBinding(
            project_id=PROJECT,
            submission_id=submission_id,
            assignment_id=assignment_id,
            candidate_id=assignment_id,
            agent_principal_id=fixture.identities[actor_name].principal_id,
        ),
    )


def review_worker_verification_evidence(
    fixture: Fixture,
    submission_id: str,
    assignment: MappingLike,
    *,
    actor_name: str,
) -> dict[str, Any]:
    return worker_verification_evidence(
        fixture,
        submission_id,
        str(assignment["assignment_id"]),
        SHA["head"],
        actor_name=actor_name,
    )


def reach_integration(
    fixture: Fixture,
    *,
    suffix: str = "",
    task_id: str = "task-1",
    head_sha: str = SHA["head"],
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    _, submitted = fixture.submit(
        request_id=f"submit-ordinary{suffix}",
        task_id=task_id,
        head_sha=head_sha,
    )
    assert submitted["ok"], submitted
    submission_id = submitted["submission"]["submission_id"]
    review = submitted["assignments"][0]
    scoped_review = fixture.accept(review, request_id=f"accept-review{suffix}")
    reviewer_name = scoped_review["identity"]["principal_id"].removeprefix("agent-")
    reviewed = fixture.backend.record_review(
        {
            **fixture.actor(reviewer_name, scoped_assignment=scoped_review),
            "request_id": f"review-approve{suffix}",
            "submission_id": submission_id,
            "assignment_id": scoped_review["assignment_id"],
            "head_sha": head_sha,
            "verdict": "approve",
            "checks": ["pytest"],
            "review_evidence": ["12 tests passed"],
        }
    )
    assert reviewed["ok"], reviewed
    integration = next(item for item in reviewed["assignments"] if item["purpose"] == "integration")
    scoped_integration = fixture.accept(integration, request_id=f"accept-integration{suffix}")
    return submission_id, scoped_review, scoped_integration


def authorize_merge(
    fixture: Fixture,
    submission_id: str,
    integration: dict[str, Any],
    *,
    suffix: str = "",
    head_sha: str = SHA["head"],
) -> dict[str, Any]:
    prepared = fixture.backend.authorize_merge(
        {
            **fixture.actor("integration", scoped_assignment=integration),
            "request_id": f"prepare-merge{suffix}",
            "submission_id": submission_id,
            "assignment_id": integration["assignment_id"],
            "head_sha": head_sha,
            "target_sha": SHA["target"],
        }
    )
    assert prepared["ok"], prepared
    assert prepared["verification_required"] is True
    assert prepared["candidate"]["prospective_merge_sha"] == SHA["merge"]
    response = fixture.backend.authorize_merge(
        {
            **fixture.actor("integration", scoped_assignment=integration),
            "request_id": f"authorize-merge{suffix}",
            "submission_id": submission_id,
            "assignment_id": integration["assignment_id"],
            "head_sha": head_sha,
            "target_sha": SHA["target"],
            "worker_verification": worker_verification_evidence(
                fixture, submission_id, integration["assignment_id"]
            ),
        }
    )
    assert response["ok"], response
    return dict(response)


def record_merge(
    fixture: Fixture,
    submission_id: str,
    integration: dict[str, Any],
    authorized: dict[str, Any],
    *,
    request_id: str = "record-merge",
) -> dict[str, Any]:
    authorization = authorized["authorization"]
    return dict(
        fixture.backend.record_merge(
            {
                **fixture.actor("integration", scoped_assignment=integration),
                "request_id": request_id,
                "submission_id": submission_id,
                "assignment_id": integration["assignment_id"],
                "authorization_id": authorization["authorization_id"],
            }
        )
    )


def reach_monitor(fixture: Fixture) -> tuple[str, dict[str, Any], dict[str, Any]]:
    submission_id, _, integration = reach_integration(fixture)
    authorized = authorize_merge(fixture, submission_id, integration)
    merged = record_merge(fixture, submission_id, integration, authorized)
    assert merged["ok"], merged
    monitor = next(item for item in merged["assignments"] if item["purpose"] == "monitor")
    scoped_monitor = fixture.accept(monitor, request_id="accept-monitor")
    return submission_id, merged, scoped_monitor


def test_ordinary_change_runs_end_to_end_with_scoped_credentials_and_git_gateway() -> None:
    fixture = Fixture()
    submit_request, submitted = fixture.submit()

    assert submitted["ok"] is True
    assert isinstance(fixture.backend, CoordinationBackend)
    assert submitted["state"] == "reviewing"
    assert submitted["verification_evidence_sha256"]
    submission_id = submitted["submission"]["submission_id"]
    review = submitted["assignments"][0]

    next_assignment = fixture.backend.assignment_next(
        {
            **fixture.actor(review["identity"]["principal_id"].removeprefix("agent-")),
            "role": "correctness",
        }
    )
    assert next_assignment["assignment"]["assignment_id"] == review["assignment_id"]
    input_bundle = next_assignment["input_bundle"]
    assert input_bundle["checkout"] == {
        "base_sha": SHA["base"],
        "head_sha": SHA["head"],
        "target_branch": "main",
        "target_sha": SHA["target"],
    }
    assert input_bundle["diff"]["changed_paths"] == ["src/planner/core.py"]
    assert input_bundle["deterministic_verification"]["evidence"]["results"] == {
        "failed": 0,
        "passed": 12,
    }
    assert input_bundle["acceptance_criteria"]["value"] == [
        "planner tests pass",
        "no claim overlap",
    ]
    assert "prompt" not in json.dumps(input_bundle).lower()
    scoped_review = fixture.accept(review, request_id="accept-review")
    assert scoped_review["identity"]["credential_id"].startswith("scoped:")
    assert_error(
        fixture.backend.assignment_next(
            {
                **fixture.actor(review["identity"]["principal_id"].removeprefix("agent-")),
                "role": "correctness",
            }
        ),
        "assignment_not_found",
    )
    reviewer = scoped_review["identity"]["principal_id"].removeprefix("agent-")
    reviewed = fixture.backend.record_review(
        {
            **fixture.actor(reviewer, scoped_assignment=scoped_review),
            "request_id": "review-approve",
            "submission_id": submission_id,
            "assignment_id": scoped_review["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
            "checks": ["pytest"],
            "review_evidence": ["12 passed"],
        }
    )
    assert reviewed["ok"] is True
    integration = next(item for item in reviewed["assignments"] if item["purpose"] == "integration")
    scoped_integration = fixture.accept(integration, request_id="accept-integration")
    authorized = authorize_merge(fixture, submission_id, scoped_integration)
    assert "token" not in authorized["authorization"]
    assert "authorization_token" not in json.dumps(fixture.backend.export_state())
    assert fixture.gateway.candidates[0].head_sha == SHA["head"]
    merged = record_merge(fixture, submission_id, scoped_integration, authorized)
    assert merged["ok"] is True
    assert merged["merge"]["merge_commit_sha"] == SHA["merge"]
    assert fixture.gateway.merges[0].required_checks == ("required/ci",)

    status = fixture.backend.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    assert status["state"] == "monitoring"
    assert status["quorum_satisfied"] is True
    assert status["merge_id"] == merged["merge"]["merge_id"]
    assert status["verification_evidence_sha256"] == submitted["verification_evidence_sha256"]

    replay = fixture.backend.submit_change(submit_request)
    assert replay == submitted
    conflict = dict(submit_request)
    conflict["head_sha"] = SHA["revert_head"]
    assert_error(fixture.backend.submit_change(conflict), "idempotency_conflict")


def test_high_risk_reviews_require_exact_signed_isolated_worker_evidence() -> None:
    fixture = Fixture()
    paths = ("src/auth/session.py",)
    _, submitted = fixture.submit(handoff_paths=paths, trusted_paths=paths)
    assert submitted["submission"]["risk_tier"] == "security_governance"
    submission_id = submitted["submission"]["submission_id"]
    assignments = {
        item["role"]: fixture.accept(item, request_id=f"accept-{item['role']}")
        for item in submitted["assignments"]
    }

    correctness = assignments["correctness"]
    correctness_name = correctness["identity"]["principal_id"].removeprefix("agent-")
    unsigned = fixture.backend.record_review(
        {
            **fixture.actor(correctness_name, scoped_assignment=correctness),
            "request_id": "unsigned-high-risk-review",
            "submission_id": submission_id,
            "assignment_id": correctness["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
            "checks": ["claimed-isolated-check"],
            "review_evidence": ["claimed-isolated-evidence"],
        }
    )
    assert_error(unsigned, "invalid_worker_verification")

    signed = review_worker_verification_evidence(
        fixture,
        submission_id,
        correctness,
        actor_name=correctness_name,
    )
    tampered = {**signed, "commit_sha": SHA["revert_head"]}
    rejected = fixture.backend.record_review(
        {
            **fixture.actor(correctness_name, scoped_assignment=correctness),
            "request_id": "tampered-high-risk-review",
            "submission_id": submission_id,
            "assignment_id": correctness["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
            "worker_verification": tampered,
        }
    )
    assert_error(rejected, "worker_verification_mismatch")

    for role, scoped in assignments.items():
        actor_name = scoped["identity"]["principal_id"].removeprefix("agent-")
        reviewed = fixture.backend.record_review(
            {
                **fixture.actor(actor_name, scoped_assignment=scoped),
                "request_id": f"signed-high-risk-{role}",
                "submission_id": submission_id,
                "assignment_id": scoped["assignment_id"],
                "head_sha": SHA["head"],
                "verdict": "approve",
                "worker_verification": review_worker_verification_evidence(
                    fixture,
                    submission_id,
                    scoped,
                    actor_name=actor_name,
                ),
            }
        )
        assert reviewed["ok"], reviewed

    state = fixture.backend.export_state()
    assert len(state["review_worker_verifications"]) == 2
    assert all(
        item["commit_sha"] == SHA["head"] for item in state["review_worker_verifications"].values()
    )


def test_assignment_polling_credential_cannot_attest_and_token_is_not_exported() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    review = submitted["assignments"][0]
    reviewer = review["identity"]["principal_id"].removeprefix("agent-")
    broad_request = {
        **fixture.actor(reviewer),
        "request_id": "broad-review",
        "submission_id": submitted["submission"]["submission_id"],
        "assignment_id": review["assignment_id"],
        "head_sha": SHA["head"],
        "verdict": "approve",
    }
    assert_error(fixture.backend.record_review(broad_request), "assignment_credential_required")

    accept_request = {
        **fixture.actor(reviewer),
        "request_id": "accept-review",
        "submission_id": submitted["submission"]["submission_id"],
        "assignment_id": review["assignment_id"],
    }
    accepted = fixture.backend.assignment_accept(accept_request)
    token = accepted["credential"]
    state = fixture.backend.export_state()
    encoded = json.dumps(state, sort_keys=True)
    assert token not in encoded
    metadata = state["assignment_credentials"][accepted["credential_id"]]
    assert metadata["submission_id"] == submitted["submission"]["submission_id"]
    assert metadata["assignment_id"] == review["assignment_id"]
    assert len(metadata["token_hash"]) == 64
    assert metadata["issued_at"].endswith("Z")
    assert metadata["expires_at"].endswith("Z")
    assert metadata["revoked_at"] is None
    assert fixture.backend.assignment_accept(accept_request)["credential"] == token


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ({"reviewer": {"principal_id": "agent-proposer"}}, "unknown_request_field"),
        ({"evidence": {"policy_active": True}}, "unknown_request_field"),
        ({"unexpected": True}, "unknown_request_field"),
    ],
)
def test_submit_rejects_unknown_and_client_identity_or_gate_fields(
    mutation: dict[str, Any], expected: str
) -> None:
    fixture = Fixture()
    _, response = fixture.submit(extra=mutation)
    assert_error(response, expected)


def test_submit_requires_exact_handoff_fence_repository_and_policy_binding() -> None:
    fixture = Fixture()
    request, _ = fixture.submit()

    stale = copy.deepcopy(request)
    stale["request_id"] = "submit-stale-fence"
    stale["fencing_token"] += 1
    assert_error(fixture.backend.submit_change(stale), "stale_fencing_token")

    wrong_branch = copy.deepcopy(request)
    wrong_branch["request_id"] = "submit-wrong-policy-branch"
    wrong_branch["_service_policy_evidence"]["target_branch"] = "release"
    assert_error(fixture.backend.submit_change(wrong_branch), "policy_binding_mismatch")

    wrong_host = copy.deepcopy(request)
    wrong_host["request_id"] = "submit-wrong-host-id"
    wrong_host["_service_policy_evidence"]["git_host_repository_id"] = "999"
    assert_error(fixture.backend.submit_change(wrong_host), "repository_binding_mismatch")

    inactive = copy.deepcopy(request)
    inactive["request_id"] = "submit-inactive-policy"
    inactive["_service_policy_evidence"]["active"] = False
    assert_error(fixture.backend.submit_change(inactive), "policy_inactive")


def test_submit_uses_only_trusted_git_paths_and_deterministic_evidence() -> None:
    fixture = Fixture()
    fixture.submission_verifier.fail = True
    unavailable_request, unavailable = fixture.submit(request_id="verifier-unavailable")
    assert_error(unavailable, "submission_verification_failed")
    assert "verifier-unavailable" in fixture.backend.export_state()["idempotency"]
    fixture.submission_verifier.fail = False
    assert_error(
        fixture.backend.submit_change(unavailable_request), "submission_verification_failed"
    )

    fixture = Fixture()
    _, mismatched_paths = fixture.submit(
        request_id="git-path-mismatch",
        handoff_paths=("src/planner/core.py",),
        trusted_paths=(".agents/agent-governance.json",),
    )
    assert_error(mismatched_paths, "handoff_binding_mismatch")


def test_pending_submission_verification_is_retriable_with_the_same_request_id() -> None:
    fixture = Fixture()
    fixture.submission_verifier.error_code = "required_checks_incomplete"
    request, pending = fixture.submit(request_id="submit-waits-for-ci")
    assert_error(pending, "verification_pending")
    assert pending["request_id"] == "submit-waits-for-ci"
    assert "submit-waits-for-ci" not in fixture.backend.export_state()["idempotency"]

    fixture.submission_verifier.error_code = None
    submitted = fixture.backend.submit_change(request)
    assert submitted["ok"] is True
    assert submitted["request_id"] == "submit-waits-for-ci"
    assert "submit-waits-for-ci" in fixture.backend.export_state()["idempotency"]

    fixture = Fixture()
    fixture.submission_verifier.deterministic_checks_passed = False
    _, forged_pass = fixture.submit(request_id="forged-pass")
    assert_error(forged_pass, "submission_hint_mismatch")

    fixture = Fixture()
    fixture.backend._submission_verification_gateway = None  # type: ignore[attr-defined]
    _, missing_gateway = fixture.submit(request_id="missing-verifier")
    assert_error(missing_gateway, "submission_verifier_unavailable")


def test_revision_reuses_submission_nonce_cohort_and_reviewer_slot() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit(request_id="initial-lineage")
    assert submitted["ok"], submitted
    submission_id = submitted["submission"]["submission_id"]
    first_assignment = submitted["assignments"][0]

    _, duplicate = fixture.submit(
        request_id="duplicate-lineage",
        head_sha=SHA["head2"],
    )
    assert_error(duplicate, "revision_required")

    _, revised = fixture.submit(
        request_id="valid-revision",
        head_sha=SHA["head2"],
        extra={"revision_of_submission_id": submission_id},
    )
    assert revised["ok"], revised
    assert revised["submission"]["submission_id"] == submission_id
    assert revised["submission"]["lineage_id"] == submission_id
    assert revised["submission"]["review_round"] == 2
    second_assignment = revised["assignments"][0]
    assert second_assignment["worker_id"] == first_assignment["worker_id"]
    assert second_assignment["cohort_id"] == first_assignment["cohort_id"]
    state = fixture.backend.export_state()
    assert set(state["verification_evidence"][submission_id]) == {"1", "2"}


def test_sensitive_verification_evidence_is_rejected_and_not_recorded() -> None:
    fixture = Fixture()
    _, response = fixture.submit(
        extra={"verification_evidence": {"metadata": {"prompt": "private"}}}
    )
    assert_error(response, "sensitive_record_field")
    assert "private" not in json.dumps(fixture.backend.export_state())


def test_catalog_and_assignment_identity_spoofing_fail_closed() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    review = submitted["assignments"][0]

    spoofed = {
        **fixture.actor(review["identity"]["principal_id"].removeprefix("agent-")),
        "request_id": "spoof-catalog",
        "submission_id": submitted["submission"]["submission_id"],
        "assignment_id": review["assignment_id"],
    }
    spoofed["delegation_root_id"] = "root-spoofed"
    spoofed["_authenticated_actor"]["delegation_root_id"] = "root-spoofed"
    assert_error(fixture.backend.assignment_accept(spoofed), "principal_catalog_mismatch")

    proposer = {
        **fixture.actor("proposer"),
        "request_id": "self-review",
        "submission_id": submitted["submission"]["submission_id"],
        "assignment_id": review["assignment_id"],
        "head_sha": SHA["head"],
        "verdict": "approve",
    }
    assert_error(fixture.backend.record_review(proposer), "assignment_identity_mismatch")


def test_stale_review_sha_and_cross_assignment_scope_are_rejected() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    review = submitted["assignments"][0]
    scoped = fixture.accept(review, request_id="accept-review")
    reviewer = scoped["identity"]["principal_id"].removeprefix("agent-")
    stale = fixture.backend.record_review(
        {
            **fixture.actor(reviewer, scoped_assignment=scoped),
            "request_id": "stale-review",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": scoped["assignment_id"],
            "head_sha": SHA["revert_head"],
            "verdict": "approve",
        }
    )
    assert_error(stale, "stale_approval")

    wrong_scope = {
        **fixture.actor(reviewer, scoped_assignment=scoped),
        "request_id": "wrong-scope",
        "submission_id": submitted["submission"]["submission_id"],
        "assignment_id": scoped["assignment_id"],
        "head_sha": SHA["head"],
        "verdict": "approve",
    }
    wrong_scope["credential_assignment_id"] = "assignment-other"
    wrong_scope["_authenticated_actor"]["assignment_id"] = "assignment-other"
    assert_error(fixture.backend.record_review(wrong_scope), "assignment_scope_mismatch")


def test_adjudication_uses_scoped_fresh_actor_then_replacement_review() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    submission_id = submitted["submission"]["submission_id"]
    review = submitted["assignments"][0]
    scoped_review = fixture.accept(review, request_id="accept-primary")
    reviewer = scoped_review["identity"]["principal_id"].removeprefix("agent-")
    rejected = fixture.backend.record_review(
        {
            **fixture.actor(reviewer, scoped_assignment=scoped_review),
            "request_id": "reject-primary",
            "submission_id": submission_id,
            "assignment_id": scoped_review["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "reject",
            "findings": [{"finding_id": "blocking-1", "summary": "unsafe edge", "blocking": True}],
        }
    )
    assert rejected["state"] == "rejected_for_revision"
    status = fixture.backend.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    assert status["reviews"] == [
        {
            "attestation_id": rejected["attestation"]["attestation_id"],
            "reviewer_principal_id": scoped_review["identity"]["principal_id"],
            "role": "correctness",
            "head_sha": SHA["head"],
            "verdict": "reject",
            "findings": [{"finding_id": "blocking-1", "summary": "unsafe edge", "blocking": True}],
            "checks": [],
            "evidence": [],
            "limitations": [],
            "timestamp": rejected["attestation"]["timestamp"],
            "expires_at": rejected["attestation"]["expires_at"],
            "integrity_hash": rejected["attestation"]["integrity_hash"],
        }
    ]
    requested = fixture.backend.adjudicate(
        {
            **fixture.actor("proposer"),
            "request_id": "request-adjudication",
            "action": "request",
            "submission_id": submission_id,
            "disputed_finding_ids": ["blocking-1"],
            "counterevidence": ["reproduction disproves edge"],
        }
    )
    assert requested["ok"] is True
    scoped_adjudicator = fixture.accept(requested["assignment"], request_id="accept-adjudicator")
    adjudicated = fixture.backend.adjudicate(
        {
            **fixture.actor("adjudicator", scoped_assignment=scoped_adjudicator),
            "request_id": "record-adjudication",
            "action": "record",
            "submission_id": submission_id,
            "assignment_id": scoped_adjudicator["assignment_id"],
            "head_sha": SHA["head"],
            "decisions": {"blocking-1": "dismiss"},
        }
    )
    assert adjudicated["ok"] is True
    replacement = next(
        item for item in adjudicated["assignments"] if item["purpose"] == "replacement_review"
    )
    assert replacement["identity"]["principal_id"] != review["identity"]["principal_id"]


def test_merge_gateway_failure_does_not_create_or_consume_authority() -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    fixture.gateway.fail_verify = True
    failed = fixture.backend.authorize_merge(
        {
            **fixture.actor("integration", scoped_assignment=integration),
            "request_id": "authorize-failed",
            "submission_id": submission_id,
            "assignment_id": integration["assignment_id"],
            "head_sha": SHA["head"],
            "target_sha": SHA["target"],
            "worker_verification": worker_verification_evidence(
                fixture, submission_id, integration["assignment_id"]
            ),
        }
    )
    assert_error(failed, "git_host_unavailable")
    assert (
        fixture.backend.approval_status(
            {**fixture.actor("proposer"), "submission_id": submission_id}
        )["state"]
        == "integration_pending"
    )
    persisted = fixture.backend.export_state()["merge_candidates"][submission_id]
    assert persisted["prospective_merge_sha"] == SHA["merge"]
    assert len(fixture.gateway.candidates) == 1

    fixture.gateway.fail_verify = False
    authorized = authorize_merge(fixture, submission_id, integration)
    assert len(fixture.gateway.candidates) == 1
    fixture.gateway.fail_merge = True
    merge_failed = record_merge(
        fixture, submission_id, integration, authorized, request_id="merge-failed"
    )
    assert_error(merge_failed, "git_host_unavailable")
    fixture.gateway.fail_merge = False
    merged = record_merge(fixture, submission_id, integration, authorized, request_id="merge-retry")
    assert merged["ok"] is True


def test_pending_merge_checks_are_retriable_but_host_failure_remains_idempotent() -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    request = {
        **fixture.actor("integration", scoped_assignment=integration),
        "request_id": "authorize-waits-for-ci",
        "submission_id": submission_id,
        "assignment_id": integration["assignment_id"],
        "head_sha": SHA["head"],
        "target_sha": SHA["target"],
        "worker_verification": worker_verification_evidence(
            fixture, submission_id, integration["assignment_id"]
        ),
    }
    fixture.gateway.verify_error_code = "required_checks_incomplete"
    pending = fixture.backend.authorize_merge(request)
    assert_error(pending, "verification_pending")
    assert pending["request_id"] == "authorize-waits-for-ci"
    assert "authorize-waits-for-ci" not in fixture.backend.export_state()["idempotency"]

    fixture.gateway.verify_error_code = None
    authorized = fixture.backend.authorize_merge(request)
    assert authorized["ok"] is True
    assert "authorize-waits-for-ci" in fixture.backend.export_state()["idempotency"]

    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    terminal_request = {
        **fixture.actor("integration", scoped_assignment=integration),
        "request_id": "authorize-host-unavailable",
        "submission_id": submission_id,
        "assignment_id": integration["assignment_id"],
        "head_sha": SHA["head"],
        "target_sha": SHA["target"],
        "worker_verification": worker_verification_evidence(
            fixture, submission_id, integration["assignment_id"]
        ),
    }
    fixture.gateway.fail_verify = True
    unavailable = fixture.backend.authorize_merge(terminal_request)
    assert_error(unavailable, "git_host_unavailable")
    assert "authorize-host-unavailable" in fixture.backend.export_state()["idempotency"]
    fixture.gateway.fail_verify = False
    assert fixture.backend.authorize_merge(terminal_request) == unavailable


def test_integration_worker_verification_is_minimized_and_candidate_bound() -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    base = {
        **fixture.actor("integration", scoped_assignment=integration),
        "submission_id": submission_id,
        "assignment_id": integration["assignment_id"],
        "head_sha": SHA["head"],
        "target_sha": SHA["target"],
    }
    prepared = fixture.backend.authorize_merge({**base, "request_id": "worker-evidence-missing"})
    assert prepared["ok"] is True
    assert prepared["verification_required"] is True
    assert prepared["candidate"]["prospective_merge_sha"] == SHA["merge"]
    assert_error(
        fixture.backend.authorize_merge(
            {
                **base,
                "request_id": "worker-evidence-raw-output",
                "worker_verification": {
                    **worker_verification_evidence(
                        fixture, submission_id, integration["assignment_id"]
                    ),
                    "raw_output": "secret",
                },
            }
        ),
        "invalid_worker_verification",
    )
    assert_error(
        fixture.backend.authorize_merge(
            {
                **base,
                "request_id": "worker-evidence-wrong-head",
                "worker_verification": worker_verification_evidence(
                    fixture,
                    submission_id,
                    integration["assignment_id"],
                    SHA["head"],
                ),
            }
        ),
        "worker_verification_mismatch",
    )
    failed_run = worker_verification_evidence(
        fixture,
        submission_id,
        integration["assignment_id"],
        exit_code=1,
    )
    assert_error(
        fixture.backend.authorize_merge(
            {
                **base,
                "request_id": "worker-evidence-failed",
                "worker_verification": failed_run,
            }
        ),
        "worker_verification_failed",
    )
    assert len(fixture.gateway.candidates) == 1


def test_executor_reported_target_race_invalidates_authorization() -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    authorized = authorize_merge(fixture, submission_id, integration)
    fixture.gateway.raced_target = "9" * 40
    raced = record_merge(fixture, submission_id, integration, authorized)
    assert_error(raced, "target_moved")
    status = fixture.backend.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    assert status["state"] == "integration_pending"
    replacement = next(item for item in status["assignments"] if item["purpose"] == "integration")
    assert replacement["target_sha"] == "9" * 40
    assert replacement["assignment_id"] != integration["assignment_id"]


def test_governed_revert_is_bound_to_monitor_assignment_and_recorded_merge() -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    authorized = authorize_merge(fixture, submission_id, integration)
    merged = record_merge(fixture, submission_id, integration, authorized)
    monitor = next(item for item in merged["assignments"] if item["purpose"] == "monitor")
    scoped_monitor = fixture.accept(monitor, request_id="accept-monitor")
    authorized_revert = fixture.backend.authorize_revert(
        {
            **fixture.actor("monitor", scoped_assignment=scoped_monitor),
            "request_id": "authorize-revert",
            "submission_id": submission_id,
            "assignment_id": scoped_monitor["assignment_id"],
            "signal": "required_ci_failure",
        }
    )
    assert authorized_revert["revert_authorized"] is True
    assert authorized_revert["monitor_attestation"]["evidence"] == list(
        fixture.gateway.monitor_evidence
    )
    assert fixture.gateway.monitor_requests == [
        MonitorVerificationRequest(
            organization_id="pilot-org",
            project_id=PROJECT,
            submission_id=submission_id,
            merge_id=merged["merge"]["merge_id"],
            target_branch="main",
            previous_target_sha=SHA["target"],
            head_sha=SHA["head"],
            merge_commit_sha=SHA["merge"],
            policy_version="1",
            policy_commit=SHA["policy"],
            policy_hash="2" * 64,
            claimed_signal=MonitorSignal.REQUIRED_CI_FAILURE,
        )
    ]
    rollback = authorized_revert["rollback_assignment"]
    scoped_rollback = fixture.accept(rollback, request_id="accept-rollback")
    claim, handoff = fixture.handoff(
        "rollback", "revert:task-1", SHA["revert_head"], request_prefix="revert"
    )
    revert_request = {
        **fixture.actor("rollback", scoped_assignment=scoped_rollback),
        "request_id": "submit-revert",
        "organization_id": "pilot-org",
        "task_id": "revert:task-1",
        "handoff_id": handoff["handoff_id"],
        "fencing_token": claim["fencing_token"],
        "head_sha": SHA["revert_head"],
        "base_sha": SHA["merge"],
        "target_branch": "main",
        "target_sha": SHA["merge"],
        "policy_version": "1",
        "deterministic_checks_passed": True,
        "verification_evidence": {"results": {"revert_applies": True}},
        "revert_of_submission_id": submission_id,
        "merge_id": merged["merge"]["merge_id"],
        "assignment_id": scoped_rollback["assignment_id"],
        "reason": "required CI regressed",
    }
    reverted = fixture.backend.submit_change(revert_request)
    assert reverted["ok"] is True
    assert reverted["submission"]["reverts_merge_id"] == merged["merge"]["merge_id"]

    wrong_merge = copy.deepcopy(revert_request)
    wrong_merge["request_id"] = "submit-revert-wrong-merge"
    wrong_merge["merge_id"] = "merge-wrong"
    assert_error(fixture.backend.submit_change(wrong_merge), "merge_binding_mismatch")


def test_monitor_signal_rejects_missing_gateway_and_client_supplied_evidence() -> None:
    fixture = Fixture()
    submission_id, _, scoped_monitor = reach_monitor(fixture)
    base = {
        **fixture.actor("monitor", scoped_assignment=scoped_monitor),
        "submission_id": submission_id,
        "assignment_id": scoped_monitor["assignment_id"],
        "signal": "required_ci_failure",
    }
    fabricated = fixture.backend.authorize_revert(
        {
            **base,
            "request_id": "fabricated-monitor-evidence",
            "monitor_evidence": ["model says CI failed"],
        }
    )
    assert_error(fabricated, "unknown_request_field")
    assert fixture.gateway.monitor_requests == []

    fixture.backend._monitor_signal_gateway = None  # type: ignore[attr-defined]
    unavailable = fixture.backend.authorize_revert(
        {**base, "request_id": "monitor-gateway-unavailable"}
    )
    assert_error(unavailable, "monitor_verifier_unavailable")


def test_monitor_signal_rejects_mismatched_trusted_subject() -> None:
    fixture = Fixture()
    submission_id, _, scoped_monitor = reach_monitor(fixture)
    fixture.gateway.monitor_mismatch = True
    response = fixture.backend.authorize_revert(
        {
            **fixture.actor("monitor", scoped_assignment=scoped_monitor),
            "request_id": "monitor-subject-mismatch",
            "submission_id": submission_id,
            "assignment_id": scoped_monitor["assignment_id"],
            "signal": "required_ci_failure",
        }
    )
    assert_error(response, "monitor_verification_mismatch")
    assert (
        fixture.backend.approval_status(
            {**fixture.actor("proposer"), "submission_id": submission_id}
        )["state"]
        == "monitoring"
    )


def test_pending_monitor_signal_is_retriable_but_generic_failure_is_terminal() -> None:
    fixture = Fixture()
    submission_id, _, scoped_monitor = reach_monitor(fixture)
    request = {
        **fixture.actor("monitor", scoped_assignment=scoped_monitor),
        "request_id": "monitor-signal-pending",
        "submission_id": submission_id,
        "assignment_id": scoped_monitor["assignment_id"],
        "signal": "required_ci_failure",
    }
    fixture.gateway.monitor_error_code = "post_merge_signal_pending"
    pending = fixture.backend.authorize_revert(request)
    assert_error(pending, "verification_pending")
    assert "monitor-signal-pending" not in fixture.backend.export_state()["idempotency"]
    fixture.gateway.monitor_error_code = None
    authorized = fixture.backend.authorize_revert(request)
    assert authorized["ok"] is True
    assert authorized["revert_authorized"] is True

    fixture = Fixture()
    submission_id, _, scoped_monitor = reach_monitor(fixture)
    terminal_request = {
        **fixture.actor("monitor", scoped_assignment=scoped_monitor),
        "request_id": "monitor-signal-failed",
        "submission_id": submission_id,
        "assignment_id": scoped_monitor["assignment_id"],
        "signal": "required_ci_failure",
    }
    fixture.gateway.monitor_error_code = "git_host_unavailable"
    failed = fixture.backend.authorize_revert(terminal_request)
    assert_error(failed, "monitor_verification_failed")
    fixture.gateway.monitor_error_code = None
    assert fixture.backend.authorize_revert(terminal_request) == failed


def test_older_monitor_is_superseded_by_later_governed_merge_on_same_branch() -> None:
    fixture = Fixture()
    submission_a, _, integration_a = reach_integration(fixture)
    authorized_a = authorize_merge(fixture, submission_a, integration_a)
    merged_a = record_merge(fixture, submission_a, integration_a, authorized_a)
    monitor_a = next(item for item in merged_a["assignments"] if item["purpose"] == "monitor")
    scoped_monitor_a = fixture.accept(monitor_a, request_id="accept-monitor-a")

    submission_b, _, integration_b = reach_integration(
        fixture,
        suffix="-b",
        task_id="task-2",
        head_sha=SHA["head2"],
    )
    authorized_b = authorize_merge(
        fixture,
        submission_b,
        integration_b,
        suffix="-b",
        head_sha=SHA["head2"],
    )
    merged_b = record_merge(
        fixture,
        submission_b,
        integration_b,
        authorized_b,
        request_id="record-merge-b",
    )
    state = fixture.backend.export_state()
    assert state["latest_merges"][f"{PROJECT}\0main"] == merged_b["merge"]["merge_id"]

    restored = GovernanceCoordinationBackend.from_state(
        state,
        selection_secret=b"approval-selection-secret-0000000",
        principal_catalog={item.principal_id: item for item in fixture.identities.values()},
        coordination_clock=fixture.clock,
        approval_clock=fixture.clock,
        nonce_source=fixture.nonces,
        assignment_credential_issuer=fixture.issuer,
        submission_verification_gateway=fixture.submission_verifier,
        merge_gateway=fixture.gateway,
        monitor_signal_gateway=fixture.gateway,
        worker_attestation_verifier=fixture.worker_attestor,
    )
    stale = restored.authorize_revert(
        {
            **fixture.actor("monitor", scoped_assignment=scoped_monitor_a),
            "request_id": "stale-monitor-a",
            "submission_id": submission_a,
            "assignment_id": scoped_monitor_a["assignment_id"],
            "signal": "protected_branch_integrity_failure",
        }
    )
    assert_error(stale, "monitor_superseded")
    assert fixture.gateway.monitor_requests == []


def test_restart_preserves_scopes_idempotency_audit_and_requires_injected_secrets() -> None:
    fixture = Fixture()
    submit_request, submitted = fixture.submit()
    review = submitted["assignments"][0]
    accepted = fixture.backend.assignment_accept(
        {
            **fixture.actor(review["identity"]["principal_id"].removeprefix("agent-")),
            "request_id": "accept-before-restart",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
        }
    )
    token = accepted["credential"]
    state = fixture.backend.export_state()
    assert token not in json.dumps(state)
    # State version 1 snapshots created before constitutional separation did
    # not persist these additive provenance fields.  Restore migrates them
    # from the signed approval assignment and validates the resulting binding.
    additive_fields = {
        "delegation_root_id",
        "delegation_lineage",
        "device_id",
        "runtime",
        "model",
        "model_family",
        "rebind_count",
    }
    for record in (
        state["accepted_assignments"][review["assignment_id"]],
        state["assignment_credentials"][accepted["credential_id"]],
    ):
        for field in additive_fields:
            record.pop(field, None)

    restored = GovernanceCoordinationBackend.from_state(
        state,
        selection_secret=b"approval-selection-secret-0000000",
        principal_catalog={item.principal_id: item for item in fixture.identities.values()},
        coordination_clock=fixture.clock,
        approval_clock=fixture.clock,
        nonce_source=fixture.nonces,
        assignment_credential_issuer=fixture.issuer,
        submission_verification_gateway=fixture.submission_verifier,
        merge_gateway=fixture.gateway,
        monitor_signal_gateway=fixture.gateway,
        worker_attestation_verifier=fixture.worker_attestor,
    )
    assert restored.submit_change(submit_request) == submitted
    replay = restored.assignment_accept(
        {
            **fixture.actor(review["identity"]["principal_id"].removeprefix("agent-")),
            "request_id": "accept-before-restart",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
        }
    )
    assert replay["ok"] is True
    assert replay["credential"] != token
    recovered_state = restored.export_state()
    assert (
        recovered_state["assignment_credentials"][accepted["credential_id"]]["revocation_reason"]
        == "response_recovery"
    )
    assert replay["acceptance"]["recovery_count"] == 1
    assert replay["input_bundle"]["assignment"]["assignment_id"] == review["assignment_id"]

    restarted_again = GovernanceCoordinationBackend.from_state(
        recovered_state,
        selection_secret=b"approval-selection-secret-0000000",
        principal_catalog={item.principal_id: item for item in fixture.identities.values()},
        coordination_clock=fixture.clock,
        approval_clock=fixture.clock,
        nonce_source=fixture.nonces,
        assignment_credential_issuer=fixture.issuer,
        submission_verification_gateway=fixture.submission_verifier,
        merge_gateway=fixture.gateway,
        monitor_signal_gateway=fixture.gateway,
        worker_attestation_verifier=fixture.worker_attestor,
    )
    exhausted = restarted_again.assignment_accept(
        {
            **fixture.actor(review["identity"]["principal_id"].removeprefix("agent-")),
            "request_id": "accept-before-restart",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
        }
    )
    assert_error(exhausted, "credential_recovery_exhausted")
    assert restored.capabilities()["features"]["scoped_assignment_credentials"] is True


def test_stopped_worker_session_rebinds_accepted_assignment_and_rejects_stale_scope() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    review = submitted["assignments"][0]
    reviewer_name = review["identity"]["principal_id"].removeprefix("agent-")
    old_scoped = fixture.accept(review, request_id="accept-before-worker-restart")
    old_worker_id = old_scoped["worker_id"]
    old_cohort_id = old_scoped["cohort_id"]
    old_credential_id = old_scoped["identity"]["credential_id"]
    identity = fixture.identities[reviewer_name]

    assert fixture.backend.stop_session(
        {
            "request_id": "stop-reviewer-for-restart",
            "session_id": identity.session_id,
            "credential_id": identity.credential_id,
        }
    )["ok"]
    new_session_id = f"{identity.session_id}-restarted"
    assert fixture.backend.start_session(
        {
            "request_id": "start-restarted-reviewer",
            "session_id": new_session_id,
            "project_id": PROJECT,
            "agent_principal_id": identity.principal_id,
            "credential_id": identity.credential_id,
            "clone_id": f"clone-{reviewer_name}",
            "worktree_id": "main",
            "roles": ["correctness"],
            "runtime": identity.runtime,
            "model": identity.model,
        }
    )["ok"]
    polling = fixture.actor(reviewer_name, session_id=new_session_id)
    rediscovered = fixture.backend.assignment_next(
        {
            **polling,
            "submission_id": submitted["submission"]["submission_id"],
        }
    )
    assert rediscovered["ok"] is True
    assert rediscovered["accepted"] is True
    assert rediscovered["rebind_required"] is True
    assert rediscovered["assignment"]["assignment_id"] == review["assignment_id"]
    stale_idempotent_replay = fixture.backend.assignment_accept(
        {
            **fixture.actor(reviewer_name),
            "request_id": "accept-before-worker-restart",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
        }
    )
    assert_error(stale_idempotent_replay, "session_inactive")

    rebound_response = fixture.backend.assignment_accept(
        {
            **polling,
            "request_id": "rebind-after-worker-restart",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
        }
    )
    assert rebound_response["ok"] is True
    rebound = dict(rebound_response["assignment"])
    assert rebound["worker_id"] == old_worker_id
    assert rebound["cohort_id"] == old_cohort_id
    assert rebound["identity"]["principal_id"] == identity.principal_id
    assert rebound["identity"]["session_id"] == new_session_id
    assert rebound["identity"]["credential_id"] != old_credential_id
    assert rebound_response["acceptance"]["rebind_count"] == 1
    rebound_state = fixture.backend.export_state()
    assert (
        rebound_state["assignment_credentials"][old_credential_id]["revocation_reason"]
        == "session_rebound"
    )

    tampered = copy.deepcopy(rebound_state)
    tampered["accepted_assignments"][review["assignment_id"]]["device_id"] = "swapped-device"
    with pytest.raises(ApprovalError, match="differs from approval authority") as invalid:
        GovernanceCoordinationBackend.from_state(
            tampered,
            selection_secret=b"approval-selection-secret-0000000",
            principal_catalog={item.principal_id: item for item in fixture.identities.values()},
            coordination_clock=fixture.clock,
            approval_clock=fixture.clock,
            nonce_source=fixture.nonces,
            assignment_credential_issuer=fixture.issuer,
            submission_verification_gateway=fixture.submission_verifier,
            merge_gateway=fixture.gateway,
            monitor_signal_gateway=fixture.gateway,
            worker_attestation_verifier=fixture.worker_attestor,
        )
    assert invalid.value.code == "invalid_state"

    stale_old_session = fixture.backend.record_review(
        {
            **fixture.actor(reviewer_name, scoped_assignment=old_scoped),
            "request_id": "stale-old-session-review",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
        }
    )
    assert_error(stale_old_session, "session_inactive")

    stale_old_scope = fixture.actor(reviewer_name, scoped_assignment=old_scoped)
    stale_old_scope["session_id"] = new_session_id
    stale_old_scope["_authenticated_actor"]["session_id"] = new_session_id
    stale_old_credential = fixture.backend.record_review(
        {
            **stale_old_scope,
            "request_id": "stale-old-credential-review",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
        }
    )
    assert_error(stale_old_credential, "credential_revoked")

    restored = GovernanceCoordinationBackend.from_state(
        rebound_state,
        selection_secret=b"approval-selection-secret-0000000",
        principal_catalog={item.principal_id: item for item in fixture.identities.values()},
        coordination_clock=fixture.clock,
        approval_clock=fixture.clock,
        nonce_source=fixture.nonces,
        assignment_credential_issuer=fixture.issuer,
        submission_verification_gateway=fixture.submission_verifier,
        merge_gateway=fixture.gateway,
        monitor_signal_gateway=fixture.gateway,
        worker_attestation_verifier=fixture.worker_attestor,
    )
    reviewed = restored.record_review(
        {
            **fixture.actor(reviewer_name, scoped_assignment=rebound),
            "request_id": "review-after-worker-restart",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
        }
    )
    assert reviewed["ok"] is True
    assert reviewed["attestation"]["reviewer"]["session_id"] == new_session_id


def test_assignment_rebind_rejects_live_parallel_session_and_model_or_principal_swap() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    review = submitted["assignments"][0]
    reviewer_name = review["identity"]["principal_id"].removeprefix("agent-")
    fixture.accept(review, request_id="accept-before-adversarial-rebind")
    identity = fixture.identities[reviewer_name]
    parallel_session = f"{identity.session_id}-parallel"
    assert fixture.backend.start_session(
        {
            "request_id": "start-parallel-reviewer",
            "session_id": parallel_session,
            "project_id": PROJECT,
            "agent_principal_id": identity.principal_id,
            "credential_id": identity.credential_id,
            "clone_id": f"clone-{reviewer_name}",
            "worktree_id": "main",
            "roles": ["correctness"],
            "runtime": identity.runtime,
            "model": identity.model,
        }
    )["ok"]
    active_swap = fixture.backend.assignment_accept(
        {
            **fixture.actor(reviewer_name, session_id=parallel_session),
            "request_id": "rebind-while-old-live",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
        }
    )
    assert_error(active_swap, "assignment_session_active")

    other_reviewer = "correct-2" if reviewer_name == "correct" else "correct"
    principal_swap = fixture.backend.assignment_accept(
        {
            **fixture.actor(other_reviewer),
            "request_id": "rebind-cross-principal",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
        }
    )
    assert_error(principal_swap, "assignment_identity_mismatch")

    assert fixture.backend.stop_session(
        {
            "request_id": "stop-original-reviewer",
            "session_id": identity.session_id,
            "credential_id": identity.credential_id,
        }
    )["ok"]
    wrong_model_session = f"{identity.session_id}-wrong-model"
    assert fixture.backend.start_session(
        {
            "request_id": "start-wrong-model-reviewer",
            "session_id": wrong_model_session,
            "project_id": PROJECT,
            "agent_principal_id": identity.principal_id,
            "credential_id": identity.credential_id,
            "clone_id": f"clone-{reviewer_name}",
            "worktree_id": "main",
            "roles": ["correctness"],
            "runtime": identity.runtime,
            "model": "swapped-model",
        }
    )["ok"]
    model_swap = fixture.backend.assignment_accept(
        {
            **fixture.actor(reviewer_name, session_id=wrong_model_session),
            "request_id": "rebind-model-swap",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
        }
    )
    assert_error(model_swap, "session_identity_mismatch")


def test_unavailable_coordination_denies_governance_and_audit_combines_sources() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    events = fixture.backend.audit_query(
        {
            "project_id": PROJECT,
            "session_id": fixture.identities["proposer"].session_id,
            "credential_id": fixture.identities["proposer"].credential_id,
        }
    )
    assert events["ok"] is True
    assert {event["audit_source"] for event in events["events"]} == {
        "coordination",
        "governance",
    }
    fixture.backend.set_available(False)
    review = submitted["assignments"][0]
    denied = fixture.backend.assignment_accept(
        {
            **fixture.actor(review["identity"]["principal_id"].removeprefix("agent-")),
            "request_id": "accept-unavailable",
            "submission_id": submitted["submission"]["submission_id"],
            "assignment_id": review["assignment_id"],
        }
    )
    assert_error(denied, "service_unavailable")


def test_status_reconciles_expired_capacity_once_and_audits_it() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    first = submitted["assignments"][0]
    fixture.clock.advance(901)
    first_status = fixture.backend.approval_status(
        {
            **fixture.actor("proposer"),
            "submission_id": submitted["submission"]["submission_id"],
        }
    )
    assert first_status["ok"] is True
    replacement = next(
        item for item in first_status["assignments"] if item["purpose"] == "primary_review"
    )
    assert replacement["worker_id"] != first["worker_id"]

    fixture.clock.advance(901)
    blocked = fixture.backend.approval_status(
        {
            **fixture.actor("proposer"),
            "submission_id": submitted["submission"]["submission_id"],
        }
    )
    assert blocked["state"] == "blocked_capacity"
    events = fixture.backend.audit_query(
        {
            "project_id": PROJECT,
            "session_id": fixture.identities["proposer"].session_id,
            "credential_id": fixture.identities["proposer"].credential_id,
            "event_types": ["assignment.capacity_timeout"],
        }
    )
    assert len(events["governance_events"]) == 2


def test_legacy_catalog_live_fields_are_discarded_from_constitutional_identity() -> None:
    fixture = Fixture()
    proposer = fixture.identities["proposer"]
    duplicate = replace(
        fixture.identities["correct"],
        session_id=proposer.session_id,
        credential_id=proposer.credential_id,
    )
    backend = GovernanceCoordinationBackend(
        fixture.backend._coordination,  # type: ignore[attr-defined]
        fixture.backend._approval,  # type: ignore[attr-defined]
        principal_catalog={
            proposer.principal_id: proposer,
            duplicate.principal_id: duplicate,
        },
    )
    catalog = backend._principal_catalog  # type: ignore[attr-defined]
    assert catalog[duplicate.principal_id].principal_id == duplicate.principal_id
    assert not hasattr(catalog[duplicate.principal_id], "session_id")
    assert not hasattr(catalog[duplicate.principal_id], "credential_id")
