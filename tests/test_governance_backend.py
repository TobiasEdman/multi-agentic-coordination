from __future__ import annotations

import copy
import hashlib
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
    SubmissionState,
    WorkerRegistration,
)
from agentic_task.backend import CoordinationBackend
from agentic_task.claim_authority import claim_authority_digest
from agentic_task.coordination import InMemoryCoordinationBackend
from agentic_task.governance_backend import (
    _MAX_HOST_EVIDENCE_PER_SESSION,
)
from agentic_task.governance_backend import (
    GovernanceCoordinationBackend,
    IssuedAssignmentCredential,
    MergeCandidateRequest,
    MergeExecutionRequest,
    MergeExecutionResult,
    MonitorVerificationRequest,
    SubmissionVerificationRequest,
    TargetMovedError,
    VerifiedMergeCandidate,
    VerifiedMonitorSignal,
    VerifiedSubmissionEvidence,
)
from agentic_task.goal_contract import ESCALATION_REASONS, goal_digest
from agentic_task.reviewer_policy import (
    REVIEWER_SYSTEM_POLICY_SHA256,
    REVIEWER_SYSTEM_POLICY_VERSION,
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
GOAL = {
    "schema_version": "1",
    "objective": "Ship the bounded planner change",
    "scope": ["src/planner/core.py"],
    "acceptance_criteria": ["planner tests pass", "no claim overlap"],
    "non_goals": ["No public publication"],
    "constraints": ["No destructive action"],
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
        self.construct_target_move: str | None = None
        self.verify_target_move: str | None = None
        self.merge_target_move: str | None = None
        self.verify_error_code: str | None = None
        self.fail_merge = False
        self.lose_first_merge_response = False
        self.remote_merge_applied = False
        self.raced_target: str | None = None
        self.monitor_requests: list[MonitorVerificationRequest] = []
        self.monitor_error_code: str | None = None
        self.monitor_mismatch = False
        self.monitor_evidence = ("required/ci failed on the exact merged SHA",)

    def construct_candidate(self, request: MergeCandidateRequest) -> VerifiedMergeCandidate:
        self.candidates.append(request)
        if self.construct_target_move is not None:
            raise TargetMovedError(self.construct_target_move)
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
            check_app_ids=(("required/ci", "github-app:ci"),),
        )

    def verify_candidate(self, request: VerifiedMergeCandidate) -> VerifiedMergeCandidate:
        if self.verify_target_move is not None:
            raise TargetMovedError(self.verify_target_move)
        if self.verify_error_code is not None:
            raise GatewayError(self.verify_error_code)
        if self.fail_verify:
            raise RuntimeError("GitHub unavailable")
        return replace(
            request,
            evidence=("required/ci attached to prospective SHA and passed",),
            check_results=(("required/ci", "github-app:ci", SHA["merge"], "success"),),
        )

    def merge(self, request: MergeExecutionRequest) -> MergeExecutionResult:
        self.merges.append(request)
        if self.merge_target_move is not None:
            raise TargetMovedError(self.merge_target_move)
        if self.fail_merge:
            raise RuntimeError("GitHub unavailable")
        if self.lose_first_merge_response and not self.remote_merge_applied:
            self.remote_merge_applied = True
            raise RuntimeError("response lost after protected ref update")
        self.remote_merge_applied = True
        return MergeExecutionResult(
            observed_head_sha=request.head_sha,
            observed_target_sha=self.raced_target or request.target_sha,
            merge_commit_sha=request.prospective_merge_sha,
            goal_sha256=request.goal_sha256,
            policy_commit=request.policy_commit,
            policy_hash=request.policy_hash,
            required_ci_sha256=request.required_ci_sha256,
            required_check_apps=request.required_check_apps,
            successful_check_results=request.successful_check_results,
            pull_request_number=request.pull_request_number,
            pull_request_node_id=request.pull_request_node_id,
            reviewer_system_policy_version=request.reviewer_system_policy_version,
            reviewer_system_policy_sha256=request.reviewer_system_policy_sha256,
            task_id=request.task_id,
            coordination_metadata_paths=request.coordination_metadata_paths,
            claim_authority_sha256=request.claim_authority_sha256,
            submission_kind=request.submission_kind,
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


class FakeDeliveryGateway:
    supported_kinds = frozenset({"github_comment", "github_review", "github_merge"})

    """External-observation gateway stand-in; never exercised in these tests."""

    def submit(self, request: object) -> object:  # pragma: no cover - unused
        raise AssertionError("delivery submission is not exercised in these tests")

    def observe(self, request: object) -> None:
        return None


class FakeSubmissionVerifier:
    def __init__(self) -> None:
        self.requests: list[SubmissionVerificationRequest] = []
        self.fail = False
        self.error_code: str | None = None
        self.changed_paths = ("src/planner/core.py",)
        self.deterministic_checks_passed = True
        self.goal_contract: dict[str, Any] | None = None
        self.escalation_reasons: tuple[str, ...] = ()
        self.required_checks = (("required/ci", "github-app:ci"),)
        self.coordination_metadata_paths: tuple[str, ...] = ()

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
            goal_contract=self.goal_contract,
            required_checks=(
                self.required_checks
                if self.goal_contract is not None
                else ()
            ),
            check_results=(
                tuple(
                    (name, app_id, request.head_sha, "success")
                    for name, app_id in self.required_checks
                )
                if self.goal_contract is not None
                else ()
            ),
            escalation_reasons=self.escalation_reasons,
            pull_request_number=27 if self.goal_contract is not None else None,
            pull_request_node_id="PR_kwDO-test-27" if self.goal_contract is not None else None,
            coordination_metadata_paths=self.coordination_metadata_paths,
            claim_authority=request.claim_authority,
            submission_kind=request.submission_kind,
        )


class Fixture:
    def __init__(
        self, *, watcher_principals: tuple[str, ...] = ("agent-proposer", "agent-correct"),
    ) -> None:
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
        openai_named = {"proposer", "integration", "monitor", "rollback"}
        self.identities = {
            name: AgentIdentity(
                principal_id=f"agent-{name}",
                delegation_root_id=f"root-{name}",
                delegation_lineage=(),
                device_id=f"device-{name}",
                runtime="codex" if name in openai_named else "claude",
                model=f"model-{families.get(name, name)}",
                model_family=families.get(name, f"family-{name}"),
                session_id=f"session-{name}",
                credential_id=f"credential-{name}",
                vendor="openai" if name in openai_named else "anthropic",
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
        self.active_binding_key = b"active-binding-test-signing-key-000000000"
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
            active_binding_signing_key=self.active_binding_key,
            active_binding_ttl_seconds=30 * 60,
            delivery_gateway=FakeDeliveryGateway(),
            autonomous_watcher_principals=watcher_principals,
            # Long lease so single-proof setup survives the clock advances the
            # scenario tests perform; the default production lease is 900s and
            # is exercised by the dedicated deployed-stack tests below.
            watcher_lease_seconds=24 * 60 * 60,
        )
        self.prove_runtime_watchers()

    def prove_runtime_watchers(self) -> None:
        """Establish live watcher leases for both required runtimes."""

        for name in ("proposer", "correct"):
            response = self.backend.read_deliveries(
                {
                    **self.actor(name),
                    "request_id": f"watcher-poll-{name}-{self.clock().isoformat()}",
                    "project_id": PROJECT,
                }
            )
            assert response["ok"], response

    def enable_goal(self) -> None:
        self.submission_verifier.goal_contract = dict(GOAL)

    def policy(self) -> dict[str, Any]:
        return {
            "organization_id": "pilot-org",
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

    def active_binding_base(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "repository_root": "/srv/collaborator/example-consumer",
            "organization_id": "pilot-org",
            "project_id": PROJECT,
            "canonical_remote": REMOTE,
            "git_host_repository_id": HOST_ID,
            "service_identity": "governance-pilot-service",
            "target_branch": "main",
            "policy_version": "1",
            "policy_commit": SHA["policy"],
            "policy_hash": "2" * 64,
            "adapter_sha256": "3" * 64,
            "git_executable": "/usr/bin/git",
            "git_sha256": "4" * 64,
            "allowed_read_tools": ["Read", "Glob", "Grep"],
        }

    def register_active_binding(self, *, request_id: str = "binding-register") -> dict[str, Any]:
        response = self.backend.register_active_binding(
            {
                **self.actor("proposer"),
                "request_id": request_id,
                "idempotency_key": request_id,
                "binding": self.active_binding_base(),
            }
        )
        assert response["ok"], response
        return dict(response)

    def actor(
        self,
        name: str,
        *,
        scoped_assignment: MappingLike | None = None,
        session_id: str | None = None,
        credential_id: str | None = None,
    ) -> dict[str, Any]:
        if scoped_assignment is not None:
            name = str(scoped_assignment["identity"]["principal_id"]).removeprefix("agent-")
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
        prepare_only: bool = False,
        submission_kind: str = "implementation",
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
            "submission_kind": submission_kind,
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
        if self.submission_verifier.goal_contract is not None:
            prepared_request = {**request, "action": "prepare", "request_id": f"{request_id}-prepare"}
            prepared = self.backend.submit_change(prepared_request)
            if not prepared["ok"]:
                return prepared_request, dict(prepared)
            if prepared.get("state") == "human_escalation_required":
                return prepared_request, dict(prepared)
            if prepare_only:
                return prepared_request, dict(prepared)
            acknowledgement = prepared["acknowledgement"]
            request.update(
                {
                    "action": "submit",
                    "goal_challenge_id": acknowledgement["challenge_id"],
                    "goal_acknowledgement": acknowledgement,
                }
            )
        response = dict(self.backend.submit_change(request))
        return request, response

    def goal_review_ack(
        self, submission_id: str, *, head_sha: str, verdict: str
    ) -> dict[str, str]:
        status = self.backend.approval_status(
            {**self.actor("proposer"), "submission_id": submission_id}
        )
        assert status["ok"], status
        return {
            "goal_sha256": str(status["goal_sha256"]),
            "reviewed_sha": head_sha,
            "policy_version": str(status["policy_version"]),
            "policy_commit": str(status["policy_commit"]),
            "policy_hash": str(status["policy_hash"]),
            "required_ci_sha256": str(status["required_ci_sha256"]),
            "verdict": "PASS" if verdict == "approve" else "NEEDS_CHANGES",
            "reviewer_system_policy_version": REVIEWER_SYSTEM_POLICY_VERSION,
            "reviewer_system_policy_sha256": REVIEWER_SYSTEM_POLICY_SHA256,
        }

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


def finalize_prepared(
    fixture: Fixture,
    request: MappingLike,
    prepared: MappingLike,
    *,
    request_id: str,
    updates: MappingLike | None = None,
) -> MappingLike:
    acknowledgement = prepared["acknowledgement"]
    final = {
        **request,
        "request_id": request_id,
        "action": "submit",
        "goal_challenge_id": acknowledgement["challenge_id"],
        "goal_acknowledgement": acknowledgement,
        **(updates or {}),
    }
    return dict(fixture.backend.submit_change(final))


def test_host_evidence_is_session_bound_idempotent_and_restart_safe() -> None:
    fixture = Fixture()
    captured_at = fixture.clock().isoformat().replace("+00:00", "Z")
    request = {
        **fixture.actor("correct"),
        "request_id": "host-evidence-first",
        "run_id": "two-host-run-1",
        "host_id": "colleague_b-mac",
        "observation_sha256": "sha256:" + "a" * 64,
        "captured_at": captured_at,
    }
    first = fixture.backend.record_host_evidence(request)
    assert first["ok"], first
    receipt = first["host_evidence"]
    assert receipt["human_principal_id"] == "human-correct"
    assert receipt["agent_principal_id"] == "agent-correct"
    assert receipt["device_id"] == fixture.identities["correct"].device_id
    assert receipt["clone_id"] == "clone-correct"
    assert receipt["worktree_id"] == "main"
    assert receipt["session_id"] == fixture.identities["correct"].session_id
    assert receipt["credential_id"] == fixture.identities["correct"].credential_id

    replay = fixture.backend.record_host_evidence(
        {**request, "request_id": "host-evidence-lost-response-retry"}
    )
    assert replay["ok"]
    assert replay["host_evidence"] == receipt
    events = fixture.backend.audit_query(
        {**fixture.actor("proposer"), "project_id": PROJECT, "limit": 999}
    )["events"]
    assert sum(event["event_type"] == "host_evidence.recorded" for event in events) == 1

    restored = GovernanceCoordinationBackend.from_state(
        fixture.backend.export_state(),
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
    after_restart = restored.record_host_evidence(
        {**request, "request_id": "host-evidence-after-restart"}
    )
    assert after_restart["ok"]
    assert after_restart["host_evidence"] == receipt
    conflict = restored.record_host_evidence(
        {
            **request,
            "request_id": "host-evidence-conflict",
            "observation_sha256": "sha256:" + "b" * 64,
        }
    )
    assert_error(conflict, "host_evidence_conflict")
    # A different principal recording the same (run_id, host_id) gets its own
    # record instead of taking the pair. Previously whoever wrote first owned it
    # permanently: the legitimate agent received host_evidence_conflict on every
    # attempt, and the only recovery was a fresh run_id and another two-human
    # physical acceptance. The read path selects by the agent the bundle
    # declares for the host, so the extra record cannot pass verification.
    another_principal = restored.record_host_evidence(
        {
            **fixture.actor("security"),
            "request_id": "host-evidence-another-principal",
            "run_id": "two-host-run-1",
            "host_id": "colleague_b-mac",
            "observation_sha256": "sha256:" + "a" * 64,
            "captured_at": captured_at,
        }
    )
    assert another_principal["ok"], another_principal
    assert (
        another_principal["host_evidence"]["agent_principal_id"]
        != receipt["agent_principal_id"]
    )
    # The original agent keeps its own record and stays idempotent.
    unaffected = restored.record_host_evidence(
        {**request, "request_id": "host-evidence-after-foreign-record"}
    )
    assert unaffected["ok"], unaffected
    assert unaffected["host_evidence"] == receipt


def test_host_evidence_is_quota_bounded_per_session() -> None:
    """One session cannot append unbounded immutable audit for a project.

    Without a bound, any canonical role could write one event per distinct
    (run_id, host_id) until the project's audit passed the query cap, at which
    point capture_service reports a truncated history and physical acceptance is
    unobtainable for that project forever, because the audit is append-only.
    """

    fixture = Fixture()
    captured_at = fixture.clock().isoformat().replace("+00:00", "Z")
    accepted = 0
    for index in range(_MAX_HOST_EVIDENCE_PER_SESSION + 4):
        response = fixture.backend.record_host_evidence(
            {
                **fixture.actor("security"),
                "request_id": f"host-evidence-flood-{index}",
                "run_id": f"flood-run-{index}",
                "host_id": "colleague_b-mac",
                "observation_sha256": "sha256:" + f"{index:064x}",
                "captured_at": captured_at,
            }
        )
        if response["ok"]:
            accepted += 1
            continue
        assert_error(response, "host_evidence_quota_exhausted")
        break

    assert accepted == _MAX_HOST_EVIDENCE_PER_SESSION


def test_host_evidence_rejects_scoped_or_inactive_session_credentials() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    assignment = submitted["assignments"][0]
    scoped = fixture.accept(assignment, request_id="host-evidence-accept")
    scoped_result = fixture.backend.record_host_evidence(
        {
            **fixture.actor("correct", scoped_assignment=scoped),
            "request_id": "host-evidence-scoped",
            "run_id": "two-host-run-1",
            "host_id": "colleague_b-mac",
            "observation_sha256": "sha256:" + "a" * 64,
            "captured_at": fixture.clock().isoformat().replace("+00:00", "Z"),
        }
    )
    assert_error(scoped_result, "base_session_credential_required")

    identity = fixture.identities["correct"]
    assert fixture.backend.stop_session(
        {
            "request_id": "stop-host-evidence-session",
            "session_id": identity.session_id,
            "credential_id": identity.credential_id,
        }
    )["ok"]
    inactive = fixture.backend.record_host_evidence(
        {
            **fixture.actor("correct"),
            "request_id": "host-evidence-inactive",
            "run_id": "two-host-run-2",
            "host_id": "colleague_b-mac",
            "observation_sha256": "sha256:" + "b" * 64,
            "captured_at": fixture.clock().isoformat().replace("+00:00", "Z"),
        }
    )
    assert_error(inactive, "session_inactive")

    unknown_fixture = Fixture()
    unknown = unknown_fixture.backend.record_host_evidence(
        {
            **unknown_fixture.actor("correct"),
            "request_id": "host-evidence-unknown-field",
            "run_id": "two-host-run-3",
            "host_id": "colleague_b-mac",
            "observation_sha256": "sha256:" + "c" * 64,
            "captured_at": unknown_fixture.clock().isoformat().replace("+00:00", "Z"),
            "claimed_device_id": "device-forged",
        }
    )
    assert_error(unknown, "unknown_request_field")

    revoked_fixture = Fixture()
    revoked_identity = revoked_fixture.identities["correct"]
    assert revoked_fixture.backend.revoke_credential(
        {
            "request_id": "revoke-host-evidence-credential",
            "credential_id": revoked_identity.credential_id,
        }
    )["ok"]
    revoked = revoked_fixture.backend.record_host_evidence(
        {
            **revoked_fixture.actor("correct"),
            "request_id": "host-evidence-revoked",
            "run_id": "two-host-run-4",
            "host_id": "colleague_b-mac",
            "observation_sha256": "sha256:" + "d" * 64,
            "captured_at": revoked_fixture.clock().isoformat().replace("+00:00", "Z"),
        }
    )
    assert_error(revoked, "credential_revoked")

    expired_fixture = Fixture()
    expired_fixture.clock.advance(3601)
    expired = expired_fixture.backend.record_host_evidence(
        {
            **expired_fixture.actor("correct"),
            "request_id": "host-evidence-expired",
            "run_id": "two-host-run-5",
            "host_id": "colleague_b-mac",
            "observation_sha256": "sha256:" + "e" * 64,
            "captured_at": expired_fixture.clock().isoformat().replace("+00:00", "Z"),
        }
    )
    assert_error(expired, "session_expired")


def test_acceptance_snapshot_binds_audit_and_status_in_one_receipt() -> None:
    fixture = Fixture()
    _, submitted = fixture.submit()
    submission_id = submitted["submission"]["submission_id"]
    response = fixture.backend.acceptance_snapshot(
        {
            **fixture.actor("proposer"),
            "request_id": "acceptance-snapshot",
            "submission_id": submission_id,
            "limit": 999,
        }
    )
    assert response["ok"], response
    snapshot = response["acceptance_snapshot"]
    supplied = snapshot.pop("snapshot_sha256")
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    assert supplied == "sha256:" + hashlib.sha256(encoded).hexdigest()
    assert snapshot["project_id"] == PROJECT
    assert snapshot["submission_id"] == submission_id
    assert snapshot["approval_status"]["submission_id"] == submission_id
    assert "server_time" not in snapshot["approval_status"]
    assert any(event["event_type"] == "submission.created" for event in snapshot["events"])

    fixture.clock.advance(1)
    repeated = fixture.backend.acceptance_snapshot(
        {
            **fixture.actor("proposer"),
            "request_id": "acceptance-snapshot-repeated",
            "submission_id": submission_id,
            "limit": 999,
        }
    )
    assert repeated["ok"]
    assert repeated["acceptance_snapshot"] == {**snapshot, "snapshot_sha256": supplied}


def test_goal_challenge_is_explicit_single_use_and_persisted() -> None:
    fixture = Fixture()
    fixture.enable_goal()
    request, prepared = fixture.submit(request_id="challenge", prepare_only=True)
    assert prepared["ok"], prepared
    contract = prepared["challenge"]["contract"]
    assert contract["writer_principal_id"] == fixture.identities["proposer"].principal_id
    assert contract["writer_session_id"] == fixture.identities["proposer"].session_id
    assert contract["head_sha"] == SHA["head"]
    assert contract["base_sha"] == SHA["base"]
    assert contract["target_sha"] == SHA["target"]
    assert contract["policy_commit"] == SHA["policy"]
    assert contract["required_check_apps"] == [["required/ci", "github-app:ci"]]
    assert contract["claim_authority_sha256"] == claim_authority_digest(
        fixture.submission_verifier.requests[-1].claim_authority
    )

    restored = GovernanceCoordinationBackend.from_state(
        fixture.backend.export_state(),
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
    fixture.backend = restored
    submitted = finalize_prepared(
        fixture, request, prepared, request_id="challenge-submit"
    )
    assert submitted["ok"], submitted
    replay = finalize_prepared(fixture, request, prepared, request_id="challenge-replay")
    assert_error(replay, "goal_challenge_used")


@pytest.mark.parametrize("drift", ["goal", "target", "policy", "checks"])
def test_goal_challenge_rejects_any_contract_drift(drift: str) -> None:
    fixture = Fixture()
    fixture.enable_goal()
    request, prepared = fixture.submit(request_id=f"challenge-{drift}", prepare_only=True)
    updates: dict[str, Any] = {}
    if drift == "goal":
        assert fixture.submission_verifier.goal_contract is not None
        fixture.submission_verifier.goal_contract["objective"] = "Changed objective"
    elif drift == "target":
        updates["target_sha"] = SHA["head2"]
    elif drift == "policy":
        evidence = dict(request["_service_policy_evidence"])
        evidence["policy_hash"] = "4" * 64
        updates["_service_policy_evidence"] = evidence
    else:
        fixture.submission_verifier.required_checks = (
            ("required/ci", "github-app:different-ci"),
        )
    response = finalize_prepared(
        fixture,
        request,
        prepared,
        request_id=f"challenge-{drift}-submit",
        updates=updates,
    )
    assert_error(response, "goal_challenge_mismatch")


def test_goal_challenge_expires_and_wrong_echo_fails_closed() -> None:
    fixture = Fixture()
    fixture.enable_goal()
    request, prepared = fixture.submit(request_id="challenge-expiry", prepare_only=True)
    wrong = dict(prepared)
    wrong["acknowledgement"] = {
        **prepared["acknowledgement"],
        "goal_sha256": "sha256:" + "0" * 64,
    }
    mismatched = finalize_prepared(
        fixture, request, wrong, request_id="challenge-wrong-echo"
    )
    assert_error(mismatched, "goal_acknowledgement_mismatch")
    fixture.clock.advance(301)
    expired = finalize_prepared(
        fixture, request, prepared, request_id="challenge-expired"
    )
    assert_error(expired, "goal_challenge_expired")


@pytest.mark.parametrize("reason", sorted(ESCALATION_REASONS))
def test_committed_goal_escalation_never_issues_challenge_or_assignment(
    reason: str,
) -> None:
    fixture = Fixture()
    fixture.enable_goal()
    fixture.submission_verifier.escalation_reasons = (reason,)

    _, response = fixture.submit(request_id=f"escalate-{reason}")

    assert response["ok"] is True
    assert response["state"] == "human_escalation_required"
    assert response["escalation"]["reasons"] == [reason]
    assert response["escalation"]["goal_sha256"] == goal_digest(GOAL)
    assert response["assignments"] == []
    assert fixture.backend._submission_challenges == {}  # type: ignore[attr-defined]
    assert fixture.backend._submission_ids == []  # type: ignore[attr-defined]
    restored = GovernanceCoordinationBackend.from_state(
        fixture.backend.export_state(),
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
    fixture.backend = restored
    fixture.submission_verifier.escalation_reasons = ()
    _, retried = fixture.submit(request_id=f"retry-{reason}")
    assert retried["state"] == "human_escalation_required"
    assert retried["escalation"]["escalation_id"] == response["escalation"][
        "escalation_id"
    ]


def test_goal_control_plane_path_terminally_escalates_before_challenge() -> None:
    fixture = Fixture()
    fixture.enable_goal()
    protected_path = "src/agentic_task/approval.py"
    assert fixture.submission_verifier.goal_contract is not None
    fixture.submission_verifier.goal_contract["scope"] = [protected_path]

    _, response = fixture.submit(
        request_id="protected-goal-path",
        handoff_paths=(protected_path,),
        trusted_paths=(protected_path,),
    )

    assert response["ok"] is True
    assert response["state"] == "human_escalation_required"
    assert response["escalation"]["reasons"] == ["security_or_legal"]
    assert response["assignments"] == []
    assert fixture.backend._submission_challenges == {}  # type: ignore[attr-defined]
    assert fixture.backend._submission_ids == []  # type: ignore[attr-defined]

    fixture.backend = GovernanceCoordinationBackend.from_state(
        fixture.backend.export_state(),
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
    _, retry = fixture.submit(
        request_id="protected-goal-path-retry",
        handoff_paths=(protected_path,),
        trusted_paths=(protected_path,),
    )
    assert retry["state"] == "human_escalation_required"
    assert retry["escalation"]["escalation_id"] == response["escalation"][
        "escalation_id"
    ]


def test_task_proposal_runs_challenge_cross_vendor_review_and_atomic_merge() -> None:
    fixture = Fixture()
    task_path = ".agents/tasks/0008.json"

    submission_id, review, integration = reach_integration(
        fixture,
        suffix="-task-proposal",
        task_id="0008",
        submission_kind="task_proposal",
        paths=(task_path,),
    )

    submission = fixture.backend._approval.submission(submission_id)  # type: ignore[attr-defined]
    context = dict(submission.trusted_context)
    assert context["submission_kind"] == "task_proposal"
    assert submission.paths == (task_path,)
    assert submission.risk_tier.value == "ordinary"
    assert review["identity"]["vendor"] == "anthropic"
    authorized = authorize_merge(
        fixture,
        submission_id,
        integration,
        suffix="-task-proposal",
    )
    assert authorized["authorization"]["autonomous"] is True
    assert fixture.backend._merge_authorizations[  # type: ignore[attr-defined]
        authorized["authorization"]["authorization_id"]
    ]["submission_kind"] == "task_proposal"
    merged = record_merge(
        fixture,
        submission_id,
        integration,
        authorized,
        request_id="record-task-proposal",
    )
    assert merged["ok"], merged
    assert fixture.gateway.merges[-1].submission_kind == "task_proposal"


def test_task_proposal_protected_future_scope_terminally_escalates_before_review() -> None:
    fixture = Fixture()
    fixture.enable_goal()
    task_path = ".agents/tasks/0008.json"
    assert fixture.submission_verifier.goal_contract is not None
    fixture.submission_verifier.goal_contract["scope"] = [
        task_path,
        "src/agentic_task/approval.py",
    ]
    fixture.submission_verifier.coordination_metadata_paths = (task_path,)

    _, response = fixture.submit(
        request_id="task-proposal-protected-scope",
        task_id="0008",
        handoff_paths=(task_path,),
        trusted_paths=(task_path,),
        submission_kind="task_proposal",
    )

    assert response["ok"] is True
    assert response["state"] == "human_escalation_required"
    assert response["assignments"] == []
    assert response["escalation"]["reasons"] == ["security_or_legal"]
    assert fixture.backend._submission_challenges == {}  # type: ignore[attr-defined]


def test_phase_b_keeps_task_metadata_in_scope_but_excludes_it_from_risk() -> None:
    fixture = Fixture()
    fixture.enable_goal()
    task_path = ".agents/tasks/0008.json"
    fixture.submission_verifier.coordination_metadata_paths = (task_path,)
    assert fixture.submission_verifier.goal_contract is not None
    fixture.submission_verifier.goal_contract["scope"] = [
        task_path,
        "src/planner/core.py",
    ]

    _, response = fixture.submit(
        request_id="phase-b-after-task-proposal",
        task_id="0008",
        handoff_paths=(task_path, "src/planner/core.py"),
        trusted_paths=(task_path, "src/planner/core.py"),
        submission_kind="implementation",
    )

    assert response["ok"], response
    assert response["state"] == "reviewing"
    submission = response["submission"]
    assert submission["risk_tier"] == "ordinary"
    assert submission["paths"] == [task_path, "src/planner/core.py"]
    assert response["assignments"]


def test_goal_review_limitation_is_terminal_and_survives_restart() -> None:
    fixture = Fixture()
    fixture.enable_goal()
    _, submitted = fixture.submit(request_id="review-limitation")
    submission_id = submitted["submission"]["submission_id"]
    assignment = submitted["assignments"][0]
    scoped = fixture.accept(assignment, request_id="accept-review-limitation")
    reviewer = scoped["identity"]["principal_id"].removeprefix("agent-")

    limited = fixture.backend.record_review(
        {
            **fixture.actor(reviewer, scoped_assignment=scoped),
            "request_id": "record-review-limitation",
            "submission_id": submission_id,
            "assignment_id": scoped["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
            "limitations": ["One acceptance criterion could not be established."],
        }
    )

    assert limited["ok"] is True
    assert limited["state"] == "human_escalation_required"
    assert limited["escalation_reasons"] == ["ambiguous_goal"]
    assert limited["assignments"] == []

    fixture.backend = GovernanceCoordinationBackend.from_state(
        fixture.backend.export_state(),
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
    retried = fixture.backend.record_review(
        {
            **fixture.actor(reviewer, scoped_assignment=scoped),
            "request_id": "retry-review-without-limitation",
            "submission_id": submission_id,
            "assignment_id": scoped["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
            "goal_acknowledgement": fixture.goal_review_ack(
                submission_id, head_sha=SHA["head"], verdict="approve"
            ),
        }
    )
    assert retried["ok"] is False
    status = fixture.backend.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    assert status["state"] == "human_escalation_required"
    assert status["escalation_reasons"] == ["ambiguous_goal"]
    assert status["assignments"] == []


@pytest.mark.parametrize("reason", sorted(ESCALATION_REASONS))
def test_authenticated_reviewer_escalation_is_terminal_and_durable(reason: str) -> None:
    fixture = Fixture()
    fixture.enable_goal()
    _, submitted = fixture.submit(request_id=f"review-escalate-{reason}")
    assert submitted["ok"], submitted
    submission_id = submitted["submission"]["submission_id"]
    assignment = submitted["assignments"][0]
    scoped = fixture.accept(assignment, request_id=f"accept-escalate-{reason}")
    reviewer = scoped["identity"]["principal_id"].removeprefix("agent-")

    escalated = fixture.backend.record_review(
        {
            **fixture.actor(reviewer, scoped_assignment=scoped),
            "request_id": f"record-escalate-{reason}",
            "submission_id": submission_id,
            "assignment_id": scoped["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "reject",
            "escalation_reasons": [reason],
        }
    )

    assert escalated["ok"] is True
    assert escalated["state"] == "human_escalation_required"
    assert escalated["escalation_reasons"] == [reason]
    assert escalated["assignments"] == []
    status = fixture.backend.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    assert status["state"] == "human_escalation_required"
    assert status["escalation_reasons"] == [reason]
    assert status["assignments"] == []
    restored = GovernanceCoordinationBackend.from_state(
        fixture.backend.export_state(),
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
    restored_status = restored.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    assert restored_status["state"] == "human_escalation_required"
    assert restored_status["escalation_reasons"] == [reason]
    assert restored_status["assignments"] == []


def worker_verification_evidence(
    fixture: Fixture,
    submission_id: str,
    assignment_id: str,
    commit_sha: str = SHA["merge"],
    *,
    exit_code: int = 0,
    timed_out: bool = False,
    actor_name: str | None = None,
) -> dict[str, Any]:
    if actor_name is None:
        assignment = next(
            item
            for item in fixture.backend._approval.assignments(submission_id)
            if item.assignment_id == assignment_id
        )
        actor_name = assignment.identity.principal_id.removeprefix("agent-")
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
    submission_kind: str = "implementation",
    paths: tuple[str, ...] = ("src/planner/core.py",),
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    fixture.enable_goal()
    if submission_kind == "task_proposal":
        assert fixture.submission_verifier.goal_contract is not None
        fixture.submission_verifier.goal_contract["scope"] = [
            paths[0],
            *GOAL["scope"],
        ]
    fixture.submission_verifier.coordination_metadata_paths = (
        paths if submission_kind == "task_proposal" else ()
    )
    _, submitted = fixture.submit(
        request_id=f"submit-ordinary{suffix}",
        task_id=task_id,
        head_sha=head_sha,
        handoff_paths=paths,
        trusted_paths=paths,
        submission_kind=submission_kind,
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
            "goal_acknowledgement": fixture.goal_review_ack(
                submission_id, head_sha=head_sha, verdict="approve"
            ),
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
    integration_name = integration["identity"]["principal_id"].removeprefix("agent-")
    prepared = fixture.backend.authorize_merge(
        {
            **fixture.actor(integration_name, scoped_assignment=integration),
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
            **fixture.actor(integration_name, scoped_assignment=integration),
            "request_id": f"authorize-merge{suffix}",
            "submission_id": submission_id,
            "assignment_id": integration["assignment_id"],
            "head_sha": head_sha,
            "target_sha": SHA["target"],
            "worker_verification": worker_verification_evidence(
                fixture,
                submission_id,
                integration["assignment_id"],
                actor_name=integration_name,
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
    integration_name = integration["identity"]["principal_id"].removeprefix("agent-")
    return dict(
        fixture.backend.record_merge(
            {
                **fixture.actor(integration_name, scoped_assignment=integration),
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
    fixture.enable_goal()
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
            "goal_acknowledgement": fixture.goal_review_ack(
                submission_id, head_sha=SHA["head"], verdict="approve"
            ),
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
    assert fixture.gateway.merges[0].required_check_apps == (
        ("required/ci", "github-app:ci"),
    )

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


def test_claim_task_metadata_is_verified_but_not_misclassified_as_governance() -> None:
    fixture = Fixture()
    task_id = "0001"
    task_path = f".agents/tasks/{task_id}.json"
    paths = (task_path, "src/planner/core.py")
    fixture.enable_goal()
    fixture.submission_verifier.goal_contract = {
        **GOAL,
        "scope": list(paths),
    }
    fixture.submission_verifier.coordination_metadata_paths = (task_path,)

    _, submitted = fixture.submit(
        request_id="claim-metadata-submit",
        task_id=task_id,
        handoff_paths=paths,
        trusted_paths=paths,
    )

    assert submitted["ok"], submitted
    assert submitted["submission"]["risk_tier"] == "ordinary"
    submission_id = submitted["submission"]["submission_id"]
    review = submitted["assignments"][0]
    scoped_review = fixture.accept(review, request_id="claim-metadata-review-accept")
    reviewer = scoped_review["identity"]["principal_id"].removeprefix("agent-")
    reviewed = fixture.backend.record_review(
        {
            **fixture.actor(reviewer, scoped_assignment=scoped_review),
            "request_id": "claim-metadata-review",
            "submission_id": submission_id,
            "assignment_id": scoped_review["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
            "checks": ["pytest"],
            "review_evidence": ["exact task authority and candidate reviewed"],
            "goal_acknowledgement": fixture.goal_review_ack(
                submission_id, head_sha=SHA["head"], verdict="approve"
            ),
        }
    )
    assert reviewed["ok"], reviewed
    integration = next(
        item for item in reviewed["assignments"] if item["purpose"] == "integration"
    )
    scoped_integration = fixture.accept(
        integration, request_id="claim-metadata-integration-accept"
    )
    authorized = authorize_merge(
        fixture, submission_id, scoped_integration, suffix="-claim-metadata"
    )
    assert authorized["authorization"]["autonomous"] is True
    metadata = next(iter(fixture.backend._merge_authorizations.values()))  # type: ignore[attr-defined]
    assert metadata["coordination_metadata_paths"] == [task_path]


@pytest.mark.parametrize(
    ("record", "field", "value"),
    [
        ("claim", "claim_id", "claim-stale"),
        ("claim", "fencing_token", 999),
        ("claim", "lease_expires_at", "2026-08-21T12:31:00.000000Z"),
        ("claim", "handoff_id", "handoff-stale"),
        ("handoff", "commit_sha", SHA["head2"]),
        ("handoff", "changed_paths", ["src/other.py"]),
    ],
)
def test_atomic_merge_rejects_stale_service_claim_after_restart(
    record: str, field: str, value: object
) -> None:
    fixture = Fixture()
    fixture.enable_goal()
    submission_id, _, integration = reach_integration(
        fixture, suffix=f"-claim-stale-{field}"
    )
    authorized = authorize_merge(
        fixture,
        submission_id,
        integration,
        suffix=f"-claim-stale-{field}",
    )
    state = fixture.backend.export_state()
    if record == "claim":
        state["coordination"]["claims"][f"{PROJECT}\0task-1"][field] = value
    else:
        state["coordination"]["handoffs"][0][field] = value
    fixture.backend = GovernanceCoordinationBackend.from_state(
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
        active_binding_signing_key=fixture.active_binding_key,
        delivery_gateway=FakeDeliveryGateway(),
        autonomous_watcher_principals=("agent-proposer", "agent-correct"),
        watcher_lease_seconds=24 * 60 * 60,
    )
    fixture.prove_runtime_watchers()

    rejected = record_merge(
        fixture,
        submission_id,
        integration,
        authorized,
        request_id=f"record-claim-stale-{field}",
    )

    assert_error(rejected, "claim_authority_mismatch")
    assert fixture.gateway.merges == []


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


def test_goal_disagreement_terminally_escalates_and_survives_restore() -> None:
    fixture = Fixture()
    fixture.enable_goal()
    _, submitted = fixture.submit(request_id="goal-disagreement")
    submission_id = submitted["submission"]["submission_id"]
    assignment = submitted["assignments"][0]
    scoped = fixture.accept(assignment, request_id="accept-goal-disagreement")
    reviewer = scoped["identity"]["principal_id"].removeprefix("agent-")
    rejected = fixture.backend.record_review(
        {
            **fixture.actor(reviewer, scoped_assignment=scoped),
            "request_id": "reject-goal-disagreement",
            "submission_id": submission_id,
            "assignment_id": scoped["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "reject",
            "findings": [
                {"finding_id": "goal-conflict", "summary": "Goal is ambiguous", "blocking": True}
            ],
            "goal_acknowledgement": fixture.goal_review_ack(
                submission_id, head_sha=SHA["head"], verdict="reject"
            ),
        }
    )
    assert rejected["state"] == "rejected_for_revision"
    escalated = fixture.backend.adjudicate(
        {
            **fixture.actor("proposer"),
            "request_id": "dispute-goal-review",
            "action": "request",
            "submission_id": submission_id,
            "disputed_finding_ids": ["goal-conflict"],
            "counterevidence": ["Writer disagrees with reviewer."],
        }
    )
    assert escalated["state"] == "human_escalation_required"
    assert escalated["escalation_reasons"] == ["agent_disagreement"]
    assert escalated["assignments"] == []

    restored = GovernanceCoordinationBackend.from_state(
        fixture.backend.export_state(),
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
    status = restored.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    assert status["state"] == "human_escalation_required"
    assert status["escalation_reasons"] == ["agent_disagreement"]

    _, restart = fixture.submit(
        request_id="restart-after-goal-disagreement",
        head_sha=SHA["head2"],
        extra={"revision_of_submission_id": submission_id},
    )
    assert restart["state"] == "human_escalation_required"
    assert restart["escalation_reasons"] == ["agent_disagreement"]
    assert restart["assignments"] == []

    fixture.backend._approval._records[submission_id].state = (  # type: ignore[attr-defined]
        SubmissionState.REJECTED_FOR_REVISION
    )
    tampered = fixture.backend.export_state()
    with pytest.raises(ApprovalError, match="human escalation state"):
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
        fixture, submission_id, integration, authorized, request_id="merge-retry"
    )
    assert_error(merge_failed, "git_host_unavailable")
    assert "merge-retry" not in fixture.backend.export_state()["idempotency"]
    fixture.gateway.fail_merge = False
    merged = record_merge(fixture, submission_id, integration, authorized, request_id="merge-retry")
    assert merged["ok"] is True


def test_lost_merge_response_reconciles_with_same_request_after_restart() -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    authorized = authorize_merge(fixture, submission_id, integration)
    fixture.gateway.lose_first_merge_response = True

    first = record_merge(
        fixture, submission_id, integration, authorized, request_id="merge-lost-response"
    )
    assert_error(first, "git_host_unavailable")
    assert fixture.gateway.remote_merge_applied is True
    state = fixture.backend.export_state()
    assert "merge-lost-response" not in state["idempotency"]

    fixture.backend = GovernanceCoordinationBackend.from_state(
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
        active_binding_signing_key=fixture.active_binding_key,
        delivery_gateway=FakeDeliveryGateway(),
        autonomous_watcher_principals=("agent-proposer", "agent-correct"),
        watcher_lease_seconds=24 * 60 * 60,
    )
    fixture.prove_runtime_watchers()
    replay = record_merge(
        fixture, submission_id, integration, authorized, request_id="merge-lost-response"
    )
    assert replay["ok"] is True
    assert replay["merge"]["merge_commit_sha"] == SHA["merge"]
    assert len(fixture.gateway.merges) == 2
    assert fixture.backend.export_state()["recorded_merges"][submission_id] == replay["merge"][
        "merge_id"
    ]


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
    assert status["state"] == "rejected_for_revision"
    assert status["target_sha"] == "9" * 40
    assert status["assignments"] == []


@pytest.mark.parametrize("phase", ["construct", "verify", "merge"])
def test_typed_target_move_from_every_gateway_phase_requires_fresh_round(
    phase: str,
) -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    moved_target = "9" * 40
    integration_name = integration["identity"]["principal_id"].removeprefix("agent-")
    base = {
        **fixture.actor(integration_name, scoped_assignment=integration),
        "submission_id": submission_id,
        "assignment_id": integration["assignment_id"],
        "head_sha": SHA["head"],
        "target_sha": SHA["target"],
    }

    if phase == "construct":
        fixture.gateway.construct_target_move = moved_target
        response = fixture.backend.authorize_merge(
            {**base, "request_id": "typed-target-construct"}
        )
    elif phase == "verify":
        prepared = fixture.backend.authorize_merge(
            {**base, "request_id": "typed-target-prepare"}
        )
        assert prepared["ok"] is True
        fixture.gateway.verify_target_move = moved_target
        response = fixture.backend.authorize_merge(
            {
                **base,
                "request_id": "typed-target-verify",
                "worker_verification": worker_verification_evidence(
                    fixture, submission_id, integration["assignment_id"]
                ),
            }
        )
    else:
        authorized = authorize_merge(fixture, submission_id, integration)
        fixture.gateway.merge_target_move = moved_target
        response = record_merge(
            fixture,
            submission_id,
            integration,
            authorized,
            request_id="typed-target-merge",
        )

    assert_error(response, "target_moved")
    status = fixture.backend.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    assert status["state"] == "rejected_for_revision"
    assert status["target_sha"] == moved_target
    assert status["assignments"] == []
    state = fixture.backend.export_state()
    assert submission_id not in state["merge_candidates"]
    if phase == "merge":
        authorization_id = authorized["authorization"]["authorization_id"]
        assert state["merge_authorizations"][authorization_id]["invalidated_reason"] == (
            "target_moved"
        )


def test_governed_revert_terminally_requires_explicit_human_resolution() -> None:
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
    assert authorized_revert["revert_authorized"] is False
    assert authorized_revert["state"] == "human_escalation_required"
    assert authorized_revert["escalation_reasons"] == ["destructive_action"]
    assert authorized_revert["rollback_assignment"] is None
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
    _, restart = fixture.submit(
        request_id="restart-after-destructive-signal",
        head_sha=SHA["head2"],
        extra={"revision_of_submission_id": submission_id},
    )
    assert restart["state"] == "human_escalation_required"
    assert restart["escalation_reasons"] == ["destructive_action"]
    assert restart["assignments"] == []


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
    assert authorized["revert_authorized"] is False
    assert authorized["state"] == "human_escalation_required"
    assert authorized["escalation_reasons"] == ["destructive_action"]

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


def _active_binding_authorize_request(
    fixture: Fixture, receipt: MappingLike, *, request_id: str
) -> dict[str, Any]:
    return {
        **fixture.actor("proposer"),
        "request_id": request_id,
        "session_id": fixture.identities["proposer"].session_id,
        "task_id": "binding-task",
        "fencing_token": 1,
        "paths": ["src/planner/core.py"],
        "active_binding_id": receipt["active_binding_id"],
        "active_binding_sha256": receipt["active_binding_sha256"],
        "active_binding_signature_algorithm": receipt[
            "active_binding_signature_algorithm"
        ],
        "active_binding_signing_key_id": receipt["active_binding_signing_key_id"],
        "active_binding_signature": receipt["active_binding_signature"],
    }


def test_active_binding_is_signed_principal_bound_restart_safe_and_revocable() -> None:
    fixture = Fixture()
    receipt = fixture.register_active_binding()
    assert receipt["active_binding_status"] == "active"
    assert receipt["active_binding_signature_algorithm"] == "hmac-sha256-v1"
    assert receipt["active_binding_signature"].startswith("hmac-sha256:")
    assert receipt["bound_agent_principal_id"] == "agent-proposer"
    assert receipt["bound_human_principal_id"] == "human-proposer"
    assert receipt["bound_session_id"] == "session-proposer"

    claim = fixture.backend.claim(
        {
            "project_id": PROJECT,
            "session_id": fixture.identities["proposer"].session_id,
            "credential_id": fixture.identities["proposer"].credential_id,
            "request_id": "binding-claim",
            "task_id": "binding-task",
            "paths": ["src/planner/core.py"],
            "lease_seconds": 60,
        }
    )
    assert claim["ok"], claim
    authorized = fixture.backend.authorize_write(
        _active_binding_authorize_request(
            fixture, receipt, request_id="binding-authorize"
        )
    )
    assert authorized["ok"] is True
    assert authorized["authorized"] is True

    restored = GovernanceCoordinationBackend.from_state(
        fixture.backend.export_state(),
        selection_secret=b"approval-selection-secret-0000000",
        principal_catalog={item.principal_id: item for item in fixture.identities.values()},
        coordination_clock=fixture.clock,
        active_binding_signing_key=fixture.active_binding_key,
        active_binding_ttl_seconds=30 * 60,
    )
    replay = restored.authorize_write(
        _active_binding_authorize_request(
            fixture, receipt, request_id="binding-authorize-restored"
        )
    )
    assert replay["ok"] is True

    revoked = restored.revoke_active_binding(
        {
            **fixture.actor("proposer"),
            "request_id": "binding-revoke",
            "active_binding_id": receipt["active_binding_id"],
            "active_binding_sha256": receipt["active_binding_sha256"],
        }
    )
    assert revoked["ok"] is True
    assert revoked["status"] == "revoked"
    assert_error(
        restored.authorize_write(
            _active_binding_authorize_request(
                fixture, receipt, request_id="binding-after-revoke"
            )
        ),
        "active_binding_expired",
    )


def test_active_binding_rejects_forgery_wrong_principal_expiry_and_state_tamper() -> None:
    fixture = Fixture()
    receipt = fixture.register_active_binding()

    forged = _active_binding_authorize_request(
        fixture, receipt, request_id="binding-forged"
    )
    forged["active_binding_signature"] = "hmac-sha256:" + "0" * 64
    assert_error(fixture.backend.authorize_write(forged), "active_binding_mismatch")

    state = fixture.backend.export_state()
    state["active_bindings"][receipt["active_binding_id"]]["binding"][
        "allowed_read_tools"
    ] = ["Read", "update_plan"]
    with pytest.raises(ApprovalError, match="active binding receipt integrity"):
        GovernanceCoordinationBackend.from_state(
            state,
            selection_secret=b"approval-selection-secret-0000000",
            principal_catalog={item.principal_id: item for item in fixture.identities.values()},
            coordination_clock=fixture.clock,
            active_binding_signing_key=fixture.active_binding_key,
            active_binding_ttl_seconds=30 * 60,
        )

    fixture.clock.advance(30 * 60 + 1)
    assert_error(
        fixture.backend.authorize_write(
            _active_binding_authorize_request(
                fixture, receipt, request_id="binding-expired"
            )
        ),
        "active_binding_expired",
    )

    replacement_fixture = Fixture()
    replacement_receipt = replacement_fixture.register_active_binding()
    assert replacement_fixture.backend.stop_session(
        {
            "request_id": "binding-stop-original-session",
            "session_id": replacement_fixture.identities["proposer"].session_id,
            "credential_id": replacement_fixture.identities["proposer"].credential_id,
        }
    )["ok"]
    assert replacement_fixture.backend.start_session(
        {
            "request_id": "binding-start-replacement-session",
            "session_id": "session-proposer-replacement",
            "project_id": PROJECT,
            "agent_principal_id": replacement_fixture.identities["proposer"].principal_id,
            "credential_id": replacement_fixture.identities["proposer"].credential_id,
            "clone_id": "clone-proposer",
            "worktree_id": "main",
            "roles": ["proposer"],
            "runtime": replacement_fixture.identities["proposer"].runtime,
            "model": replacement_fixture.identities["proposer"].model,
        }
    )["ok"]
    wrong_principal = _active_binding_authorize_request(
        replacement_fixture,
        replacement_receipt,
        request_id="binding-wrong-principal",
    )
    wrong_principal.update(
        replacement_fixture.actor(
            "proposer", session_id="session-proposer-replacement"
        )
    )
    assert_error(
        replacement_fixture.backend.authorize_write(wrong_principal),
        "active_binding_principal_mismatch",
    )


def _degraded_authorize(
    fixture: Fixture,
    backend: GovernanceCoordinationBackend,
    submission_id: str,
    integration: dict[str, Any],
    label: str,
) -> dict[str, Any]:
    integration_name = integration["identity"]["principal_id"].removeprefix("agent-")
    return dict(
        backend.authorize_merge(
            {
                **fixture.actor(integration_name, scoped_assignment=integration),
                "request_id": f"authorize-degraded-{label}",
                "submission_id": submission_id,
                "assignment_id": integration["assignment_id"],
                "head_sha": SHA["head"],
                "target_sha": SHA["target"],
            }
        )
    )


def test_autonomous_merge_is_impossible_without_the_deployed_stack() -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    state = fixture.backend.export_state()
    catalog = {item.principal_id: item for item in fixture.identities.values()}
    base_kwargs: dict[str, Any] = dict(
        selection_secret=b"approval-selection-secret-0000000",
        principal_catalog=catalog,
        coordination_clock=fixture.clock,
        approval_clock=fixture.clock,
        nonce_source=fixture.nonces,
        assignment_credential_issuer=fixture.issuer,
        submission_verification_gateway=fixture.submission_verifier,
        merge_gateway=fixture.gateway,
        monitor_signal_gateway=fixture.gateway,
        worker_attestation_verifier=fixture.worker_attestor,
        active_binding_signing_key=fixture.active_binding_key,
        delivery_gateway=FakeDeliveryGateway(),
        autonomous_watcher_principals=("agent-proposer", "agent-correct"),
    )

    no_observation = GovernanceCoordinationBackend.from_state(
        state, **{**base_kwargs, "delivery_gateway": None}
    )
    assert_error(
        _degraded_authorize(fixture, no_observation, submission_id, integration, "no-gateway"),
        "autonomous_stack_unavailable",
    )

    unsigned = GovernanceCoordinationBackend.from_state(
        state, **{**base_kwargs, "active_binding_signing_key": None}
    )
    assert_error(
        _degraded_authorize(fixture, unsigned, submission_id, integration, "unsigned"),
        "autonomous_stack_unavailable",
    )

    # A restart wipes every watcher lease: liveness must be re-proven.
    unproven = GovernanceCoordinationBackend.from_state(state, **base_kwargs)
    assert_error(
        _degraded_authorize(fixture, unproven, submission_id, integration, "no-watchers"),
        "autonomous_stack_unavailable",
    )

    # A single runtime polling can never satisfy the cross-runtime lease.
    half_proven = GovernanceCoordinationBackend.from_state(state, **base_kwargs)
    polled = half_proven.read_deliveries(
        {
            **fixture.actor("proposer"),
            "request_id": "half-proven-poll",
            "project_id": PROJECT,
        }
    )
    assert polled["ok"], polled
    assert_error(
        _degraded_authorize(fixture, half_proven, submission_id, integration, "half-proven"),
        "autonomous_stack_unavailable",
    )

    # With the full stack live, the same authorization succeeds.
    live = GovernanceCoordinationBackend.from_state(state, **base_kwargs)
    fixture.backend = live
    fixture.prove_runtime_watchers()
    assert set(live.capabilities()["features"]["live_runtime_watchers"]) == {
        "claude",
        "codex",
    }
    authorized = authorize_merge(fixture, submission_id, integration, suffix="-stack-live")
    assert authorized["ok"] is True

    # Leases expire: a watcher that stops polling re-blocks autonomy.
    fixture.clock.advance(901)
    assert live.capabilities()["features"]["live_runtime_watchers"] == []
    with pytest.raises(ApprovalError) as expired:
        live._require_deployed_autonomous_stack(fixture.clock())
    assert expired.value.code == "autonomous_stack_unavailable"
