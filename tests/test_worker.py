from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
from typing import Any, Mapping

import pytest

from agentic_task.attestation import HMACWorkerAttestor, WorkerAttestationBinding
from agentic_task.isolated_runner import RunnerResult
from agentic_task.rollback import RollbackExecution
from agentic_task.worker import (
    GitCandidateFetcher,
    GitSubmissionFetcher,
    IntegrationDecision,
    MonitorDecision,
    ReviewDecision,
    RollbackProposalDecision,
    VerificationPlan,
    WorkerController,
    WorkerError,
)
from agentic_task.reviewer_policy import (
    REVIEWER_SYSTEM_POLICY_SHA256,
    REVIEWER_SYSTEM_POLICY_VERSION,
)


def _hash(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _work(
    *, role: str = "correctness", purpose: str = "primary_review", goal: bool = False
) -> dict[str, Any]:
    bundle = {
        "schema_version": "1",
        "assignment": {
            "assignment_id": "assignment-1",
            "submission_id": "submission-1",
            "lineage_id": "submission-1",
            "review_round": 1,
            "worker_id": "worker-1",
            "role": role,
            "purpose": purpose,
            "cohort_id": "cohort-1",
        },
        "task": {
            "organization_id": "org-1",
            "repository_id": "example-consumer-pilot",
            "task_id": "task-1",
        },
        "checkout": {
            "target_branch": "main",
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "target_sha": "a" * 40,
        },
        "diff": {
            "changed_paths": ["README.md"],
            "path_count": 1,
            "risk_tier": "ordinary",
            "risk_reason": "ordinary",
        },
        "policy": {"version": "1", "commit": "c" * 40, "hash": "d" * 64},
        "coordination": {},
        "deterministic_verification": {"evidence_sha256": "e" * 64, "evidence": {}},
        "acceptance_criteria": {
            "sha256": "f" * 64,
            "value": ["tests pass", "no protected-path bypass"],
        },
    }
    if goal:
        bundle["goal_contract"] = {
            "sha256": "sha256:" + "1" * 64,
            "value": {
                "schema_version": "1",
                "objective": "Ship the exact reviewed change.",
                "scope": ["README.md"],
                "acceptance_criteria": ["Required checks pass."],
                "non_goals": [],
                "constraints": [],
            },
            "writer_acknowledgement": {"verdict": "ACKNOWLEDGED"},
            "pull_request": {"number": 42, "node_id": "PR_node_42"},
        }
        bundle["required_ci"] = {
            "sha256": "2" * 64,
            "required": [["required/ci", "github-app:ci"]],
            "successful": [["required/ci", "github-app:ci", "b" * 40, "success"]],
        }
    assignment = {
        "assignment_id": "assignment-1",
        "submission_id": "submission-1",
        "review_round": 1,
        "role": role,
        "purpose": purpose,
        "identity": {"principal_id": "agent-1"},
        "input_bundle_hash": _hash(bundle),
    }
    return {
        "ok": True, "assignment": assignment, "input_bundle": bundle,
        "work": {"operation": "evaluate"},
    }


class PollingBackend:
    def __init__(self, work: Mapping[str, Any]) -> None:
        self.work = dict(work)
        self.calls: list[tuple[str, Mapping[str, Any]]] = []

    def assignment_next(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append(("assignment_next", dict(request)))
        return self.work

    def assignment_accept(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append(("assignment_accept", dict(request)))
        return {**self.work, "credential": "agv1.scoped.secret"}

    def heartbeat(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append(("heartbeat", dict(request)))
        return {"ok": True}


class ScopedBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Mapping[str, Any]]] = []

    def __getattr__(self, operation: str) -> Any:
        def invoke(request: Mapping[str, Any]) -> Mapping[str, Any]:
            self.calls.append((operation, dict(request)))
            if operation == "authorize_merge":
                if "worker_verification" not in request:
                    assignment_id = str(request["assignment_id"])
                    return {
                        "ok": True,
                        "verification_required": True,
                        "candidate": {
                            "candidate_id": assignment_id,
                            "repository_id": "example-consumer-pilot",
                            "target_branch": "main",
                            "head_sha": "b" * 40,
                            "target_sha": "a" * 40,
                            "prospective_merge_sha": "c" * 40,
                            "prospective_tree_sha": "d" * 40,
                            "staging_ref": f"refs/heads/agentic-integration/{assignment_id}",
                            "checks": ["required/ci"],
                            "evidence": [],
                            "check_app_ids": [["required/ci", "github-app:ci"]],
                            "check_results": [
                                ["required/ci", "github-app:ci", "c" * 40, "success"]
                            ],
                        },
                    }
                return {
                    "ok": True,
                    "authorization": {
                        "authorization_id": "authorization-1",
                    },
                }
            if operation == "record_merge":
                return {"ok": True, "merge": {"merge_id": "merge-1"}}
            return {"ok": True, "recorded": operation}

        return invoke


class Adapter:
    def __init__(self, decision: object) -> None:
        self.decision = decision
        self.contexts: list[Any] = []

    def evaluate(self, context: Any) -> Any:
        self.contexts.append(context)
        return self.decision


def _goal_decision(verdict: str, **kwargs: Any) -> ReviewDecision:
    return ReviewDecision(
        verdict,
        goal_attestation={
            "goal_sha256": "sha256:" + "1" * 64,
            "reviewed_sha": "b" * 40,
            "verdict": "PASS" if verdict == "approve" else "NEEDS_CHANGES",
            "reviewer_system_policy_version": REVIEWER_SYSTEM_POLICY_VERSION,
            "reviewer_system_policy_sha256": REVIEWER_SYSTEM_POLICY_SHA256,
        },
        **kwargs,
    )


def _controller(
    polling: PollingBackend,
    scoped: ScopedBackend,
    adapter: Adapter,
    *,
    role: str = "correctness",
    **kwargs: Any,
) -> WorkerController:
    seen_tokens: list[str] = []

    def factory(token: str) -> ScopedBackend:
        seen_tokens.append(token)
        return scoped

    kwargs.setdefault("allow_preloaded_repository", True)
    controller = WorkerController(
        polling,
        factory,
        adapter,
        session_id="session-1",
        agent_principal_id="agent-1",
        role=role,
        **kwargs,
    )
    controller.seen_tokens = seen_tokens  # type: ignore[attr-defined]
    return controller


def test_worker_requires_trusted_materialization_by_default() -> None:
    with pytest.raises(ValueError, match="trusted submission fetcher"):
        WorkerController(
            PollingBackend(_work()),
            lambda _token: ScopedBackend(),
            Adapter(ReviewDecision("approve")),
            session_id="session-1",
            agent_principal_id="agent-1",
            role="correctness",
        )


def test_worker_materializes_assignment_before_adapter() -> None:
    polling = PollingBackend(_work())
    scoped = ScopedBackend()
    calls: list[str] = []

    def materialize(assignment: Mapping[str, Any], bundle: Mapping[str, Any]) -> None:
        assert assignment["assignment_id"] == "assignment-1"
        assert bundle["checkout"]["head_sha"] == "b" * 40
        calls.append("materialize")

    class OrderedAdapter(Adapter):
        def evaluate(self, context: Any) -> Any:
            assert calls == ["materialize"]
            calls.append("adapter")
            return super().evaluate(context)

    controller = _controller(
        polling,
        scoped,
        OrderedAdapter(ReviewDecision("approve")),
        submission_fetcher=materialize,
        candidate_fetcher=lambda _repository, _candidate: None,
        allow_preloaded_repository=False,
    )

    assert controller.run_once().operation == "record_review"
    assert calls == ["materialize", "adapter"]


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [("approve", "PASS"), ("reject", "NEEDS_CHANGES")],
)
def test_worker_derives_goal_review_acknowledgement_from_immutable_bundle(
    verdict: str, expected: str
) -> None:
    polling = PollingBackend(_work(goal=True))
    scoped = ScopedBackend()
    findings = (
        ({"finding_id": "finding-1", "summary": "Needs a fix", "blocking": True},)
        if verdict == "reject"
        else ()
    )
    controller = _controller(
        polling,
        scoped,
        Adapter(_goal_decision(verdict, findings=findings)),
    )

    assert controller.run_once().operation == "record_review"
    payload = scoped.calls[0][1]
    assert payload["goal_acknowledgement"] == {
        "goal_sha256": "sha256:" + "1" * 64,
        "reviewed_sha": "b" * 40,
        "policy_version": "1",
        "policy_commit": "c" * 40,
        "policy_hash": "d" * 64,
        "required_ci_sha256": "2" * 64,
        "verdict": expected,
        "reviewer_system_policy_version": REVIEWER_SYSTEM_POLICY_VERSION,
        "reviewer_system_policy_sha256": REVIEWER_SYSTEM_POLICY_SHA256,
    }


def test_worker_routes_goal_escalation_without_synthesizing_pass() -> None:
    polling = PollingBackend(_work(goal=True))
    scoped = ScopedBackend()
    controller = _controller(
        polling,
        scoped,
        Adapter(
            ReviewDecision(
                "approve",
                evidence=("ambiguous external obligation",),
                escalation_reasons=("security_or_legal",),
            )
        ),
    )

    assert controller.run_once().operation == "record_review"
    payload = scoped.calls[0][1]
    assert payload["verdict"] == "approve"
    assert payload["escalation_reasons"] == ["security_or_legal"]
    assert "goal_acknowledgement" not in payload


def test_worker_rejects_stale_goal_bundle_before_review_mutation() -> None:
    work = _work(goal=True)
    work["input_bundle"]["goal_contract"]["sha256"] = None
    work["assignment"]["input_bundle_hash"] = _hash(work["input_bundle"])
    scoped = ScopedBackend()
    controller = _controller(
        PollingBackend(work), scoped, Adapter(_goal_decision("approve"))
    )
    with pytest.raises(
        WorkerError, match="reviewer omitted or contradicted the exact goal attestation"
    ):
        controller.run_once()
    assert scoped.calls == []


def test_review_worker_validates_bundle_and_never_returns_credential() -> None:
    polling = PollingBackend(_work())
    scoped = ScopedBackend()
    adapter = Adapter(
        ReviewDecision(
            verdict="approve",
            checks=("pytest",),
            evidence=("artifact:tests",),
        )
    )
    controller = _controller(polling, scoped, adapter)

    result = controller.run_once()

    assert result.status == "completed"
    assert result.operation == "record_review"
    assert "scoped.secret" not in repr(result)
    assert controller.seen_tokens == ["agv1.scoped.secret"]  # type: ignore[attr-defined]
    operation, request = scoped.calls[0]
    assert operation == "record_review"
    assert polling.calls[0][1]["include_accepted"] is True
    assert any(name == "heartbeat" for name, _ in polling.calls)
    assert request["head_sha"] == "b" * 40
    assert request["request_id"] == request["idempotency_key"]
    assert adapter.contexts[0].input_bundle["assignment"]["worker_id"] == "worker-1"


def test_high_risk_review_sends_signed_exact_head_verification(tmp_path: Path) -> None:
    work = _work()
    work["input_bundle"]["diff"] = {
        "changed_paths": ["src/auth/session.py"],
        "path_count": 1,
        "risk_tier": "security_governance",
        "risk_reason": "authentication surface",
    }
    work["assignment"]["input_bundle_hash"] = _hash(work["input_bundle"])
    polling = PollingBackend(work)
    scoped = ScopedBackend()

    class HeadRunner:
        image = "runner@sha256:" + "1" * 64

        def verify_commit(
            self, repository: Path, commit_sha: str, command: tuple[str, ...], **_: Any
        ) -> RunnerResult:
            assert repository == tmp_path
            assert commit_sha == "b" * 40
            assert command == ("pytest", "-q")
            return RunnerResult(
                True,
                0,
                "bounded diagnostics",
                output_sha256="2" * 64,
                commit_sha=commit_sha,
            )

    plan = VerificationPlan(
        repository=tmp_path,
        command=("pytest", "-q"),
        image_digest=HeadRunner.image,
    )
    attestor = HMACWorkerAttestor(
        b"k" * 32,
        producer_id="pilot-runner-v1",
        image_digest="sha256:" + "1" * 64,
        command_sha256=_hash(["pytest", "-q"]),
    )
    controller = _controller(
        polling,
        scoped,
        Adapter(ReviewDecision("approve")),
        isolated_runner=HeadRunner(),
        verification_plan=plan,
        worker_attestor=attestor,
    )

    assert controller.run_once().operation == "record_review"
    request = scoped.calls[0][1]
    signed = request["worker_verification"]
    assert signed["commit_sha"] == "b" * 40
    assert attestor.verify(
        signed,
        WorkerAttestationBinding(
            project_id="example-consumer-pilot",
            submission_id="submission-1",
            assignment_id="assignment-1",
            candidate_id="assignment-1",
            agent_principal_id="agent-1",
        ),
    )


def test_tampered_bundle_fails_before_assignment_acceptance() -> None:
    work = _work()
    work["input_bundle"]["checkout"]["head_sha"] = "9" * 40
    polling = PollingBackend(work)
    controller = _controller(polling, ScopedBackend(), Adapter(ReviewDecision("approve")))

    with pytest.raises(WorkerError) as raised:
        controller.run_once()

    assert raised.value.code == "input_bundle_integrity_failure"
    assert [name for name, _ in polling.calls] == ["assignment_next"]


def test_idle_poll_is_not_an_error() -> None:
    polling = PollingBackend(
        {"ok": False, "error": {"code": "assignment_not_found", "message": "none"}}
    )
    result = _controller(polling, ScopedBackend(), Adapter(ReviewDecision("approve"))).run_once()
    assert result.status == "idle"


def test_session_heartbeat_failure_stops_worker_before_adapter() -> None:
    polling = PollingBackend(_work())
    polling.heartbeat = lambda _request: {  # type: ignore[method-assign]
        "ok": False,
        "error": {"code": "session_expired", "message": "expired"},
    }
    adapter = Adapter(ReviewDecision("approve"))

    with pytest.raises(WorkerError) as raised:
        _controller(polling, ScopedBackend(), adapter).run_once()

    assert raised.value.code == "session_expired"
    assert adapter.contexts == []


class FakeRunner:
    image = "runner@sha256:" + "1" * 64

    def verify_commit(
        self, repository: Path, commit_sha: str, command: tuple[str, ...], **_: Any
    ) -> RunnerResult:
        assert repository.is_absolute()
        assert command == ("pytest", "-q")
        assert commit_sha == "c" * 40
        return RunnerResult(
            True,
            0,
            "local diagnostics only",
            output_sha256="2" * 64,
            commit_sha=commit_sha,
        )


def test_integration_requires_isolated_exact_sha_and_uses_scoped_credential(
    tmp_path: Path,
) -> None:
    polling = PollingBackend(_work(role="integration", purpose="integration"))
    scoped = ScopedBackend()
    adapter = Adapter(IntegrationDecision())
    plan = VerificationPlan(
        repository=tmp_path,
        command=("pytest", "-q"),
        image_digest=FakeRunner.image,
    )
    attestor = HMACWorkerAttestor(
        b"k" * 32,
        producer_id="pilot-runner-v1",
        image_digest="sha256:" + "1" * 64,
        command_sha256=_hash(["pytest", "-q"]),
    )
    controller = _controller(
        polling,
        scoped,
        adapter,
        role="integration",
        isolated_runner=FakeRunner(),
        verification_plan=plan,
        worker_attestor=attestor,
    )

    result = controller.run_once()

    assert result.operation == "record_merge"
    assert adapter.contexts[0].merge_candidate["prospective_merge_sha"] == "c" * 40
    assert adapter.contexts[0].isolated_verification.output == ""
    assert adapter.contexts[0].isolated_verification.output_sha256 == "2" * 64
    assert scoped.calls[0][0] == "authorize_merge"
    assert "worker_verification" not in scoped.calls[0][1]
    authorize = scoped.calls[1][1]
    signed = authorize["worker_verification"]
    assert {
        key: signed[key]
        for key in (
            "commit_sha",
            "image_digest",
            "command_sha256",
            "output_sha256",
            "exit_code",
            "timed_out",
        )
    } == {
        "commit_sha": "c" * 40,
        "image_digest": "sha256:" + "1" * 64,
        "command_sha256": _hash(["pytest", "-q"]),
        "output_sha256": "2" * 64,
        "exit_code": 0,
        "timed_out": False,
    }
    assert attestor.verify(
        signed,
        WorkerAttestationBinding(
            project_id="example-consumer-pilot",
            submission_id="submission-1",
            assignment_id="assignment-1",
            candidate_id="assignment-1",
            agent_principal_id="agent-1",
        ),
    )
    assert scoped.calls[2][0] == "record_merge"
    assert scoped.calls[2][1]["authorization_id"] == "authorization-1"
    assert "authorization_token" not in scoped.calls[2][1]


def test_sensitive_adapter_output_fails_before_attestation() -> None:
    polling = PollingBackend(_work())
    scoped = ScopedBackend()
    decision = ReviewDecision("reject", findings=({"finding_id": "f1", "prompt": "private"},))
    controller = _controller(polling, scoped, Adapter(decision))

    with pytest.raises(WorkerError) as raised:
        controller.run_once()

    assert raised.value.code == "sensitive_worker_result"
    assert scoped.calls == []


def test_monitor_sends_only_non_authoritative_signal() -> None:
    work = _work(role="monitor", purpose="monitor")
    work["input_bundle"]["workflow"] = {
        "purpose": "monitor",
        "merge": {
            "merge_id": "merge-1",
            "previous_target_sha": "a" * 40,
            "head_sha": "b" * 40,
            "merge_commit_sha": "c" * 40,
            "authorization_id": "authorization-1",
        },
    }
    work["assignment"]["input_bundle_hash"] = _hash(work["input_bundle"])
    scoped = ScopedBackend()
    controller = _controller(
        PollingBackend(work),
        scoped,
        Adapter(MonitorDecision("required_ci_failure")),
        role="monitor",
    )

    assert controller.run_once().operation == "authorize_revert"
    operation, request = scoped.calls[0]
    assert operation == "authorize_revert"
    assert request["signal"] == "required_ci_failure"
    assert "monitor_evidence" not in request


def test_rollback_controller_owns_claim_git_handoff_and_submission() -> None:
    work = _work(role="rollback", purpose="rollback")
    work["input_bundle"]["checkout"]["target_sha"] = "c" * 40
    work["input_bundle"]["workflow"] = {
        "purpose": "rollback",
        "merge": {
            "merge_id": "merge-1",
            "previous_target_sha": "a" * 40,
            "head_sha": "b" * 40,
            "merge_commit_sha": "c" * 40,
            "authorization_id": "authorization-1",
        },
        "monitor": {
            "attestation_id": "monitor-1",
            "signal": "required_ci_failure",
            "evidence": ["trusted-github-check"],
            "integrity_hash": "e" * 64,
        },
    }
    work["assignment"]["input_bundle_hash"] = _hash(work["input_bundle"])
    polling = PollingBackend(work)

    class RollbackBackend(ScopedBackend):
        def __getattr__(self, operation: str) -> Any:
            def invoke(request: Mapping[str, Any]) -> Mapping[str, Any]:
                self.calls.append((operation, dict(request)))
                if operation == "claim":
                    return {
                        "ok": True,
                        "claim": {
                            "task_id": "revert:task-1",
                            "paths": ["README.md"],
                            "fencing_token": 17,
                        },
                    }
                if operation == "authorize_write":
                    return {"ok": True, "authorized": True}
                if operation == "create_handoff":
                    return {"ok": True, "handoff": {"handoff_id": "handoff-revert-1"}}
                if operation == "submit_change":
                    return {"ok": True, "submission": {"submission_id": "submission-revert"}}
                return {"ok": True}

            return invoke

    scoped = RollbackBackend()

    class Executor:
        def execute(self, **kwargs: Any) -> RollbackExecution:
            assert [name for name, _ in scoped.calls] == ["claim", "authorize_write"]
            assert kwargs["reason"] == "Required CI failed after merge"
            return RollbackExecution(
                head_sha="d" * 40,
                base_sha="c" * 40,
                target_sha="c" * 40,
                target_branch="main",
                paths=("README.md",),
                published_ref="refs/heads/agentic-revert/assignment-1",
                verification_evidence={
                    "results": {"deterministic_commit": True},
                    "hashes": {"commit": "d" * 40},
                },
            )

    controller = _controller(
        polling,
        scoped,
        Adapter(RollbackProposalDecision("Required CI failed after merge")),
        role="rollback",
        rollback_executor=Executor(),
    )

    result = controller.run_once()

    assert result.operation == "submit_change"
    assert [name for name, _ in scoped.calls] == [
        "claim",
        "authorize_write",
        "create_handoff",
        "submit_change",
    ]
    claim = scoped.calls[0][1]
    assert claim["task_id"] == "revert:task-1"
    assert claim["paths"] == ["README.md"]
    assert claim["request_id"].endswith(":assignment-1")
    handoff = scoped.calls[2][1]
    assert handoff["commit_sha"] == "d" * 40
    assert handoff["fencing_token"] == 17
    submit = scoped.calls[3][1]
    assert submit["handoff_id"] == "handoff-revert-1"
    assert submit["revert_of_submission_id"] == "submission-1"
    assert submit["merge_id"] == "merge-1"
    assert submit["head_sha"] == "d" * 40
    assert not {
        "paths",
        "deterministic_checks_passed",
        "verification_evidence",
    } & set(submit)


def test_candidate_fetcher_accepts_only_exact_service_ref(tmp_path: Path) -> None:
    calls: list[tuple[list[str], Mapping[str, Any]]] = []
    candidate = {
        "candidate_id": "assignment-1",
        "staging_ref": "refs/heads/agentic-integration/assignment-1",
        "prospective_merge_sha": "c" * 40,
        "prospective_tree_sha": "d" * 40,
        "target_sha": "a" * 40,
        "head_sha": "b" * 40,
    }

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        output = (
            "c" * 40 + "\n" + "a" * 40 + " " + "b" * 40 + "\n" + "d" * 40 + "\n"
            if "show" in command
            else ""
        )
        return subprocess.CompletedProcess(command, 0, output, "")

    remote = "https://github.com/TobiasEdman/example-consumer.git"
    GitCandidateFetcher(remote_url=remote, run=run)(tmp_path, candidate)

    remote_fetch = next(command for command, _ in calls if remote in command)
    assert remote_fetch[-1] == (
        "+refs/heads/agentic-integration/assignment-1:refs/agentic/candidate"
    )
    assert "origin" not in remote_fetch
    assert "http.followRedirects=false" in remote_fetch
    assert "http.sslVerify=true" in remote_fetch
    remote_environment = next(kwargs["env"] for command, kwargs in calls if remote in command)
    assert remote_environment == {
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
    assert all(command[0] == "/usr/bin/git" for command, _ in calls)
    assert all("--no-replace-objects" in command for command, _ in calls)
    local_fetch = next(
        command
        for command, _ in calls
        if "protocol.file.allow=always" in command and "fetch" in command
    )
    assert local_fetch[-1] == ("+refs/agentic/candidate:refs/agentic/candidates/assignment-1")

    malicious = {**candidate, "staging_ref": "refs/heads/main"}
    with pytest.raises(WorkerError, match="candidate binding"):
        GitCandidateFetcher(remote_url=remote, run=run)(tmp_path, malicious)

    for invalid in (
        "http://github.com/TobiasEdman/example-consumer.git",
        "https://token@github.com/TobiasEdman/example-consumer.git",
        "https://github.com/TobiasEdman/example-consumer.git?redirect=yes",
    ):
        with pytest.raises(ValueError, match="exact HTTPS"):
            GitCandidateFetcher(remote_url=invalid, run=run)
    with pytest.raises(ValueError, match="unsafe override"):
        GitCandidateFetcher(
            remote_url=remote,
            run=run,
            environment={"GIT_CONFIG_COUNT": "1"},
        )
    with pytest.raises(ValueError, match="fail-closed force"):
        GitCandidateFetcher(
            remote_url=remote,
            run=run,
            environment={"GIT_ASKPASS": "/usr/local/bin/agentic-askpass"},
        )


def test_submission_fetcher_uses_exact_shas_and_private_refs(tmp_path: Path) -> None:
    calls: list[tuple[list[str], Mapping[str, Any]]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        final = command[-1]
        if "rev-parse" in command:
            if "/head^{commit}" in final:
                output = "b" * 40 + "\n"
            else:
                output = "a" * 40 + "\n"
        else:
            output = ""
        return subprocess.CompletedProcess(command, 0, output, "")

    remote = "https://github.com/TobiasEdman/example-consumer.git"
    assignment = _work()["assignment"]
    bundle = _work()["input_bundle"]
    GitSubmissionFetcher(tmp_path, remote_url=remote, run=run)(assignment, bundle)

    remote_fetch = next(command for command, _ in calls if remote in command)
    assert remote_fetch[-3:] == [
        "+" + "a" * 40 + ":refs/agentic/base",
        "+" + "b" * 40 + ":refs/agentic/head",
        "+" + "a" * 40 + ":refs/agentic/target",
    ]
    assert "origin" not in remote_fetch
    assert "http.followRedirects=false" in remote_fetch
    assert "http.sslVerify=true" in remote_fetch
    local_fetch = next(
        command
        for command, _ in calls
        if "protocol.file.allow=always" in command and "fetch" in command
    )
    assert local_fetch[-3:] == [
        "+refs/agentic/base:refs/agentic/assignments/assignment-1/base",
        "+refs/agentic/head:refs/agentic/assignments/assignment-1/head",
        "+refs/agentic/target:refs/agentic/assignments/assignment-1/target",
    ]
    remote_environment = next(kwargs["env"] for command, kwargs in calls if remote in command)
    local_environment = next(
        kwargs["env"]
        for command, kwargs in calls
        if "protocol.file.allow=always" in command and "fetch" in command
    )
    assert remote_environment["GIT_TERMINAL_PROMPT"] == "0"
    assert "GIT_TERMINAL_PROMPT" not in local_environment

    malformed = {**assignment, "assignment_id": "../../main"}
    with pytest.raises(WorkerError, match="checkout binding"):
        GitSubmissionFetcher(tmp_path, remote_url=remote, run=run)(malformed, bundle)


def test_submission_fetcher_rejects_sha_mismatch(tmp_path: Path) -> None:
    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        output = "0" * 40 + "\n" if "rev-parse" in command else ""
        return subprocess.CompletedProcess(command, 0, output, "")

    work = _work()
    fetcher = GitSubmissionFetcher(
        tmp_path,
        remote_url="https://github.com/TobiasEdman/example-consumer.git",
        run=run,
    )
    with pytest.raises(WorkerError) as raised:
        fetcher(work["assignment"], work["input_bundle"])
    assert raised.value.code == "submission_fetch_mismatch"
