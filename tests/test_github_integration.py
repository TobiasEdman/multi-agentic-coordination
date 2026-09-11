from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
from typing import Any, Callable, Mapping

import pytest

from agentic_task.claim_authority import CLAIM_AUTHORITY_FIELDS
from agentic_task.github_integration import (
    GitHubError,
    GitHubIntegration,
    GitHubTargetMoved,
    HistoricalMergeSubject,
    MergeCandidateSpec,
    PostMergeSignalSpec,
    StagedMergeCandidate,
    SubmissionVerificationSpec,
    branch_protection_payload,
)
from agentic_task.goal_contract import goal_digest


BASE = "a" * 40
HEAD = "b" * 40
MERGE = "c" * 40
TREE = "d" * 40
ARBITRARY = "e" * 40
ARBITRARY_TREE = "f" * 40
GITHUB_ACTIONS_APP_ID = 15368
INTEGRATION_APP_ID = 91234
CHECK_APPS = {
    "lint": GITHUB_ACTIONS_APP_ID,
    "project-build": GITHUB_ACTIONS_APP_ID,
    "project-check": GITHUB_ACTIONS_APP_ID,
}
REPOSITORY = "TobiasEdman/example-consumer"
REPOSITORY_ID = 1_000_000_001
REPOSITORY_NODE_ID = "R_kgDOExampleConsumer"
_DERIVE_BASE_TASK = object()


def completed_check(
    name: str,
    *,
    app_id: int = GITHUB_ACTIONS_APP_ID,
    conclusion: str = "success",
) -> dict[str, Any]:
    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "app": {"id": app_id},
    }


class FakeGitHub:
    def __init__(self) -> None:
        self.target = BASE
        self.refs: dict[str, str] = {}
        self.commits: dict[str, dict[str, Any]] = {}
        self.check_runs: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[tuple[str, str, Mapping[str, Any] | None]] = []
        self.cas_calls: list[tuple[str, str]] = []
        self.merge_sha = MERGE
        self.merge_tree = TREE
        self.merge_parents = [BASE, HEAD]
        self.compare_status = "ahead"
        self.compare_files: list[dict[str, Any]] = [
            {"filename": "src/example.py", "status": "modified"}
        ]
        self.task_record: dict[str, Any] | None = None
        self.authority_task_record: dict[str, Any] | None = None
        self.base_task_record: dict[str, Any] | None | object = _DERIVE_BASE_TASK
        self.task_response_type = "file"
        self.after_quorum_publish: Callable[[], None] | None = None
        self.pull_request: dict[str, Any] = {
            "number": 42,
            "node_id": "PR_node_42",
            "head_sha": HEAD,
            "base_sha": BASE,
            "target_branch": "main",
            "state": "OPEN",
        }
        self.merged_pull_overrides: dict[str, Any] = {}

    def request(
        self, method: str, path: str, *, body: Mapping[str, Any] | None = None
    ) -> Mapping[str, Any]:
        self.calls.append((method, path, body))
        if method == "GET" and path.endswith("/git/ref/heads/main"):
            return {"object": {"sha": self.target}}
        if method == "GET" and "/git/ref/heads/agentic-integration%2F" in path:
            if path not in self.refs:
                raise GitHubError("not_found")
            return {"object": {"sha": self.refs[path]}}
        if method == "DELETE" and "/git/ref/heads/agentic-integration%2F" in path:
            if path not in self.refs:
                raise GitHubError("not_found")
            del self.refs[path]
            return {}
        if method == "POST" and path.endswith("/git/refs"):
            assert body is not None
            encoded = f"/repos/{REPOSITORY}/git/ref/heads/" + str(body["ref"]).removeprefix(
                "refs/heads/"
            ).replace("/", "%2F")
            self.refs[encoded] = str(body["sha"])
            return {"object": {"sha": body["sha"]}}
        if method == "POST" and path.endswith("/merges"):
            assert body is not None
            encoded = f"/repos/{REPOSITORY}/git/ref/heads/" + str(body["base"]).replace("/", "%2F")
            assert self.refs[encoded] == BASE
            assert body["head"] == HEAD
            response = {
                "sha": self.merge_sha,
                "commit": {"tree": {"sha": self.merge_tree}},
                "parents": [{"sha": sha} for sha in self.merge_parents],
            }
            self.refs[encoded] = self.merge_sha
            self.commits[self.merge_sha] = {
                "sha": self.merge_sha,
                "tree": {"sha": self.merge_tree},
                "parents": [{"sha": sha} for sha in self.merge_parents],
            }
            return response
        if method == "GET" and "/git/commits/" in path:
            sha = path.rsplit("/", 1)[-1]
            return self.commits[sha]
        if method == "GET" and "/check-runs?" in path:
            sha = path.split("/commits/", 1)[1].split("/", 1)[0]
            runs = self.check_runs.get(sha, [])
            return {"total_count": len(runs), "check_runs": runs}
        if method == "GET" and "/compare/" in path:
            return {
                "status": self.compare_status,
                "ahead_by": 1,
                "behind_by": 0,
                "total_commits": 1,
                "base_commit": {"sha": BASE},
                "merge_base_commit": {"sha": BASE},
                "commits": [{"sha": HEAD}],
                "files": self.compare_files,
            }
        if method == "GET" and "/contents/.agents/tasks/" in path:
            if "?ref=agentic-task%2Fclaims%2F" in path:
                record = self.authority_task_record
            elif f"?ref={BASE}" in path:
                record = self.base_task_record
                if record is _DERIVE_BASE_TASK and self.task_record is not None:
                    record = dict(self.task_record)
                    record["status"] = "pending"
                    for field in (
                        "claimed_by",
                        "runtime",
                        "claimed_at",
                        "completed_at",
                    ):
                        record[field] = None
                    record.pop("writer_goal_acknowledgement", None)
            else:
                record = self.task_record
            if record is None:
                raise GitHubError("not_found")
            assert isinstance(record, dict)
            task_path = path.split("/contents/", 1)[1].split("?", 1)[0]
            encoded = base64.b64encode(
                json.dumps(record, sort_keys=True).encode("utf-8")
            ).decode("ascii")
            return {
                "type": self.task_response_type,
                "path": task_path,
                "encoding": "base64",
                "content": encoded,
            }
        if method == "POST" and "/statuses/" in path:
            assert body is not None
            if self.after_quorum_publish is not None:
                callback = self.after_quorum_publish
                self.after_quorum_publish = None
                callback()
            return dict(body)
        if method == "POST" and path.endswith("/check-runs"):
            assert body is not None
            run = {**dict(body), "app": {"id": INTEGRATION_APP_ID}}
            self.check_runs.setdefault(str(body["head_sha"]), []).append(run)
            return run
        raise AssertionError((method, path, body))

    def resolve_pull_request(
        self, *, head_sha: str, base_sha: str, target_branch: str
    ) -> Mapping[str, Any]:
        return dict(self.pull_request)

    def resolve_merged_pull_request(
        self,
        *,
        head_sha: str,
        target_branch: str,
        pull_request_number: int,
        pull_request_node_id: str,
        merge_commit_sha: str,
    ) -> Mapping[str, Any]:
        return {
            "number": pull_request_number,
            "node_id": pull_request_node_id,
            "state": "MERGED",
            "head_sha": head_sha,
            "target_branch": target_branch,
            "merge_commit_sha": merge_commit_sha,
            "repository_id": REPOSITORY_ID,
            "repository_node_id": REPOSITORY_NODE_ID,
            "merged_at": "2026-08-21T12:00:00Z",
            **self.merged_pull_overrides,
        }

    def compare_and_swap_protected_ref(self, *, before_sha: str, after_sha: str) -> str:
        self.cas_calls.append((before_sha, after_sha))
        if self.target != before_sha:
            raise GitHubError("github_compare_and_swap_failed")
        self.target = after_sha
        return after_sha


def integration(transport: FakeGitHub, *, isolated_check: str | None = None) -> GitHubIntegration:
    return GitHubIntegration(
        transport,
        required_check_apps=CHECK_APPS,
        integration_app_id=INTEGRATION_APP_ID,
        isolated_verification_check=isolated_check,
    )


def claimed_goal_task(
    goal: Mapping[str, Any], *, escalations: tuple[str, ...] = ()
) -> dict[str, Any]:
    digest = goal_digest(goal)
    task: dict[str, Any] = {
        "id": "0001",
        "subject": "Ship the exact example change",
        "status": "claimed",
        "created_at": "2026-08-28T08:00:00Z",
        "updated_at": "2026-08-28T08:01:00Z",
        "claimed_by": "te-codex",
        "runtime": "codex",
        "claimed_at": "2026-08-28T08:01:00Z",
        "completed_at": None,
        "goal": dict(goal),
        "goal_sha256": digest,
        "writer_goal_acknowledgement": {
            "agent_id": "te-codex",
            "runtime": "codex",
            "vendor": "openai",
            "goal_sha256": digest,
            "acknowledged_at": "2026-08-28T08:01:00Z",
        },
    }
    if escalations:
        task["escalation_reasons"] = list(escalations)
    return task


def pending_task_from_claim(task: Mapping[str, Any]) -> dict[str, Any]:
    pending = dict(task)
    pending["status"] = "pending"
    for field in ("claimed_by", "runtime", "claimed_at", "completed_at"):
        pending[field] = None
    pending.pop("writer_goal_acknowledgement", None)
    return pending


def pending_goal_task(goal: Mapping[str, Any], *, task_id: str = "0001") -> dict[str, Any]:
    return {
        "id": task_id,
        "subject": "Establish the exact example change",
        "status": "pending",
        "created_at": "2026-08-28T08:00:00Z",
        "updated_at": "2026-08-28T08:00:00Z",
        "goal": dict(goal),
        "goal_sha256": goal_digest(goal),
    }


def service_claim_authority(**overrides: object) -> dict[str, Any]:
    authority: dict[str, Any] = {
        "schema_version": "1",
        "authority": "service-database",
        "project_id": "example-consumer-pilot",
        "task_id": "0001",
        "claim_id": "claim-00000001",
        "claim_version": "fencing:1",
        "fencing_token": 1,
        "lease_expires_at": "2026-08-28T08:31:00Z",
        "handoff_id": "handoff-00000001",
        "handoff_commit_sha": HEAD,
        "handoff_paths_sha256": "1" * 64,
        "status": "handed_off",
        "agent_principal_id": "te-codex",
        "session_id": "session-te-codex",
        "runtime": "codex",
        "vendor": "openai",
        "claimed_at": "2026-08-28T08:01:00Z",
    }
    authority.update(overrides)
    return authority


def claimed_legacy_task() -> dict[str, Any]:
    """Representative v3 claim: valid/readable, never autonomous."""

    return {
        "id": "0001",
        "subject": "Legacy explicitly human-authorized bootstrap task",
        "status": "claimed",
        "created_at": "2026-08-28T08:00:00Z",
        "updated_at": "2026-08-28T08:01:00Z",
        "claimed_by": "te-codex",
        "runtime": "codex",
        "claimed_at": "2026-08-28T08:01:00Z",
        "completed_at": None,
    }


def spec() -> MergeCandidateSpec:
    return MergeCandidateSpec(
        candidate_id="assignment-1",
        repository=REPOSITORY,
        target_branch="main",
        target_sha=BASE,
        head_sha=HEAD,
        required_checks=tuple(CHECK_APPS),
    )


def monitor_spec(signal: str) -> PostMergeSignalSpec:
    return PostMergeSignalSpec(
        merge_id="merge-1",
        repository=REPOSITORY,
        target_branch="main",
        previous_target_sha=BASE,
        merge_commit_sha=MERGE,
        required_checks=tuple(CHECK_APPS),
        claimed_signal=signal,
    )


def successful_candidate(transport: FakeGitHub) -> StagedMergeCandidate:
    candidate = integration(transport).construct_candidate(spec())
    transport.check_runs[MERGE] = [completed_check(name) for name in CHECK_APPS]
    return candidate


def historical_subject() -> HistoricalMergeSubject:
    return HistoricalMergeSubject(
        repository=REPOSITORY,
        repository_id=REPOSITORY_ID,
        repository_node_id=REPOSITORY_NODE_ID,
        target_branch="main",
        head_sha=HEAD,
        target_sha=BASE,
        merge_commit_sha=MERGE,
        merge_tree_sha=TREE,
        pull_request_number=42,
        pull_request_node_id="PR_node_42",
    )


def test_historical_merge_observation_ignores_live_branch_staging_and_checks() -> None:
    transport = FakeGitHub()
    transport.target = ARBITRARY
    transport.refs.clear()
    transport.check_runs[MERGE] = [completed_check("lint", conclusion="failure")]
    transport.commits[MERGE] = {
        "sha": MERGE,
        "tree": {"sha": TREE},
        "parents": [{"sha": BASE}, {"sha": HEAD}],
    }
    guards: list[str] = []
    github = GitHubIntegration(
        transport,
        required_check_apps=CHECK_APPS,
        integration_app_id=INTEGRATION_APP_ID,
        clock=lambda: datetime(2026, 8, 21, 12, 5, tzinfo=timezone.utc),
    )

    observed = github.observe_merge(
        historical_subject(), guard=lambda: guards.append("checked")
    )

    assert observed.subject == historical_subject()
    assert observed.merged_at == "2026-08-21T12:00:00Z"
    assert observed.observed_at == "2026-08-21T12:05:00Z"
    assert observed.subject_sha256 == historical_subject().sha256
    assert guards == ["checked", "checked", "checked"]
    assert transport.cas_calls == []
    assert all(call[0] == "GET" for call in transport.calls)


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ({"repository_id": REPOSITORY_ID + 1}, "historical_merge_repository_mismatch"),
        ({"repository_node_id": "R_other_repo"}, "historical_merge_repository_mismatch"),
        ({"state": "OPEN"}, "invalid_pull_request_subject"),
        ({"number": 43}, "invalid_pull_request_subject"),
        ({"node_id": "PR_other"}, "invalid_pull_request_subject"),
        ({"head_sha": ARBITRARY}, "invalid_pull_request_subject"),
        ({"target_branch": "release"}, "invalid_pull_request_subject"),
        ({"merge_commit_sha": ARBITRARY}, "invalid_pull_request_subject"),
        ({"merged_at": "not-a-time"}, "invalid_merge_observation_time"),
    ],
)
def test_historical_merge_observation_rejects_substituted_pull_proof(
    mutation: dict[str, Any], code: str
) -> None:
    transport = FakeGitHub()
    transport.commits[MERGE] = {
        "sha": MERGE,
        "tree": {"sha": TREE},
        "parents": [{"sha": BASE}, {"sha": HEAD}],
    }
    transport.merged_pull_overrides = mutation

    with pytest.raises(GitHubError) as error:
        integration(transport).observe_merge(historical_subject(), guard=lambda: None)

    assert error.value.code == code
    assert transport.cas_calls == []


@pytest.mark.parametrize("mutation", ["sha", "tree", "first_parent", "second_parent"])
def test_historical_merge_observation_rejects_substituted_commit_proof(
    mutation: str,
) -> None:
    transport = FakeGitHub()
    commit = {
        "sha": MERGE,
        "tree": {"sha": TREE},
        "parents": [{"sha": BASE}, {"sha": HEAD}],
    }
    if mutation == "sha":
        commit["sha"] = ARBITRARY
    elif mutation == "tree":
        commit["tree"] = {"sha": ARBITRARY_TREE}
    elif mutation == "first_parent":
        commit["parents"][0] = {"sha": ARBITRARY}
    else:
        commit["parents"][1] = {"sha": ARBITRARY}
    transport.commits[MERGE] = commit

    with pytest.raises(GitHubError):
        integration(transport).observe_merge(historical_subject(), guard=lambda: None)

    assert transport.cas_calls == []


def test_protection_binds_every_context_to_expected_app() -> None:
    payload = branch_protection_payload(
        integration_app_slug="example-consumer-governance",
        integration_app_id=INTEGRATION_APP_ID,
        required_check_apps=CHECK_APPS,
        organization_owned=True,
    )
    assert payload["restrictions"] == {
        "users": [],
        "teams": [],
        "apps": ["example-consumer-governance"],
    }
    required = payload["required_status_checks"]
    assert required["strict"] is True
    assert required["contexts"] == []
    assert required["checks"] == [
        {"context": "agent-governance/quorum", "app_id": INTEGRATION_APP_ID},
        {"context": "lint", "app_id": GITHUB_ACTIONS_APP_ID},
        {"context": "project-build", "app_id": GITHUB_ACTIONS_APP_ID},
        {"context": "project-check", "app_id": GITHUB_ACTIONS_APP_ID},
    ]
    assert payload["enforce_admins"] is True
    assert payload["allow_force_pushes"] is False
    assert payload["allow_deletions"] is False


def test_protection_rejects_personal_repo_and_empty_checks() -> None:
    with pytest.raises(ValueError, match="organization-owned"):
        branch_protection_payload(
            integration_app_slug="example-consumer-governance",
            integration_app_id=INTEGRATION_APP_ID,
            required_check_apps=CHECK_APPS,
            organization_owned=False,
        )
    with pytest.raises(ValueError, match="nonempty"):
        branch_protection_payload(
            integration_app_slug="example-consumer-governance",
            integration_app_id=INTEGRATION_APP_ID,
            required_check_apps={},
            organization_owned=True,
        )


def test_service_constructs_candidate_with_github_merge_endpoint() -> None:
    transport = FakeGitHub()
    candidate = integration(transport).construct_candidate(spec())

    assert candidate.prospective_merge_sha == MERGE
    assert candidate.prospective_tree_sha == TREE
    assert candidate.staging_ref == "refs/heads/agentic-integration/assignment-1"
    assert (
        "POST",
        f"/repos/{REPOSITORY}/merges",
        {
            "base": "agentic-integration/assignment-1",
            "head": HEAD,
            "commit_message": "Agentic governance candidate: assignment-1",
        },
    ) in transport.calls


def test_existing_arbitrary_tree_is_deleted_not_adopted() -> None:
    transport = FakeGitHub()
    staging_path = f"/repos/{REPOSITORY}/git/ref/heads/agentic-integration%2Fassignment-1"
    transport.refs[staging_path] = ARBITRARY
    transport.commits[ARBITRARY] = {
        "sha": ARBITRARY,
        "tree": {"sha": ARBITRARY_TREE},
        "parents": [{"sha": BASE}, {"sha": HEAD}],
    }

    candidate = integration(transport).construct_candidate(spec())

    assert candidate.prospective_merge_sha == MERGE
    assert candidate.prospective_tree_sha == TREE
    assert ("DELETE", staging_path, None) in transport.calls
    assert not any(
        method == "GET" and path.endswith(f"/git/commits/{ARBITRARY}")
        for method, path, _ in transport.calls
    )


def test_merge_response_parent_or_tree_mismatch_is_rejected() -> None:
    transport = FakeGitHub()
    transport.merge_parents = [BASE, ARBITRARY]
    with pytest.raises(GitHubError, match="parents_mismatch"):
        integration(transport).construct_candidate(spec())

    transport = FakeGitHub()
    # The endpoint says one tree while the Git database says another.
    original_request = transport.request

    def mismatched_request(
        method: str, path: str, *, body: Mapping[str, Any] | None = None
    ) -> Mapping[str, Any]:
        result = original_request(method, path, body=body)
        if method == "POST" and path.endswith("/merges"):
            transport.commits[MERGE]["tree"] = {"sha": ARBITRARY_TREE}
        return result

    transport.request = mismatched_request  # type: ignore[method-assign]
    with pytest.raises(GitHubError, match="tree_mismatch"):
        integration(transport).construct_candidate(spec())


def test_poll_retry_reuses_persisted_candidate_after_ci_starts() -> None:
    transport = FakeGitHub()
    github = integration(transport)
    candidate = github.construct_candidate(spec())
    merge_calls = sum(path.endswith("/merges") for _, path, _ in transport.calls)

    with pytest.raises(GitHubError, match="required_checks_incomplete"):
        github.verify_candidate(candidate)
    transport.check_runs[MERGE] = [completed_check(name) for name in CHECK_APPS]
    assert github.verify_candidate(candidate) == {name: "success" for name in CHECK_APPS}
    assert sum(path.endswith("/merges") for _, path, _ in transport.calls) == merge_calls


def test_wrong_app_and_name_only_status_cannot_satisfy_check() -> None:
    transport = FakeGitHub()
    candidate = integration(transport).construct_candidate(spec())
    transport.check_runs[MERGE] = [completed_check(name, app_id=999) for name in CHECK_APPS]

    with pytest.raises(GitHubError, match="required_checks_incomplete") as raised:
        integration(transport).verify_candidate(candidate)
    assert raised.value.details["checks"]["lint"] == {
        "expected_app_id": GITHUB_ACTIONS_APP_ID,
        "observed_app_ids": [999],
        "states": [],
    }
    assert not any("/status" in path for _, path, _ in transport.calls)


def test_workflow_edit_cannot_self_approve_with_github_actions_checks() -> None:
    transport = FakeGitHub()
    transport.compare_files = [{"filename": ".github/workflows/ci.yml", "status": "modified"}]
    candidate = integration(transport).construct_candidate(spec())
    transport.check_runs[MERGE] = [completed_check(name) for name in CHECK_APPS]

    with pytest.raises(
        GitHubError,
        match="trusted_ci_self_modification_requires_isolated_verification",
    ) as raised:
        integration(transport).verify_candidate(candidate)
    assert raised.value.details == {"trusted_ci_paths": (".github/workflows/ci.yml",)}


def test_workflow_edit_requires_service_owned_isolated_check() -> None:
    isolated = "agent-governance/isolated-verification"
    transport = FakeGitHub()
    transport.compare_files = [{"filename": ".github/scripts/verify.sh", "status": "modified"}]
    github = integration(transport, isolated_check=isolated)
    candidate = github.construct_candidate(spec())
    transport.check_runs[MERGE] = [
        *(completed_check(name) for name in CHECK_APPS),
        completed_check(isolated, app_id=GITHUB_ACTIONS_APP_ID),
    ]

    with pytest.raises(
        GitHubError,
        match="trusted_ci_self_modification_requires_isolated_verification",
    ) as raised:
        github.verify_candidate(candidate)
    assert raised.value.details["checks"][isolated]["expected_app_id"] == (INTEGRATION_APP_ID)

    transport.check_runs[MERGE][-1] = completed_check(isolated, app_id=INTEGRATION_APP_ID)
    assert github.verify_candidate(candidate)[isolated] == "success"


def test_controller_attestation_publishes_exact_app_owned_isolated_check() -> None:
    isolated = "agent-governance/isolated-verification"
    transport = FakeGitHub()
    transport.compare_files = [{"filename": ".github/workflows/ci.yml", "status": "modified"}]
    github = integration(transport, isolated_check=isolated)
    candidate = github.construct_candidate(spec())
    transport.check_runs[MERGE] = [completed_check(name) for name in CHECK_APPS]

    assert github.publish_isolated_verification(
        candidate,
        producer_id="pilot-isolated-runner-v1",
        output_sha256="e" * 64,
        signature="f" * 64,
    )
    assert github.verify_candidate(candidate)[isolated] == "success"
    method, path, body = next(
        call for call in transport.calls if call[0] == "POST" and call[1].endswith("/check-runs")
    )
    assert method == "POST"
    assert path == f"/repos/{REPOSITORY}/check-runs"
    assert body == {
        "name": isolated,
        "head_sha": MERGE,
        "status": "completed",
        "conclusion": "success",
        "external_id": f"agentic-isolated:assignment-1:{'e' * 64}",
        "output": {
            "title": "Isolated governance verification passed",
            "summary": f"producer=pilot-isolated-runner-v1;output_sha256={'e' * 64}",
        },
    }


def test_submission_workflow_edit_also_requires_isolated_check() -> None:
    isolated = "agent-governance/isolated-verification"
    transport = FakeGitHub()
    transport.compare_files = [{"filename": ".github/workflows/ci.yml", "status": "modified"}]
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]
    request = SubmissionVerificationSpec(
        repository=REPOSITORY,
        target_branch="main",
        base_sha=BASE,
        head_sha=HEAD,
        target_sha=BASE,
        required_checks=tuple(CHECK_APPS),
    )
    with pytest.raises(
        GitHubError,
        match="trusted_ci_self_modification_requires_isolated_verification",
    ):
        integration(transport, isolated_check=isolated).verify_submission(request)

    transport.check_runs[HEAD].append(completed_check(isolated, app_id=INTEGRATION_APP_ID))
    verified = integration(transport, isolated_check=isolated).verify_submission(request)
    assert isolated in verified.checks


@pytest.mark.parametrize("conclusion", ["neutral", "skipped", "pending", "failure"])
def test_required_check_must_affirmatively_succeed(conclusion: str) -> None:
    transport = FakeGitHub()
    candidate = integration(transport).construct_candidate(spec())
    transport.check_runs[MERGE] = [completed_check(name) for name in CHECK_APPS]
    transport.check_runs[MERGE][0]["conclusion"] = conclusion

    with pytest.raises(GitHubError, match="required_checks_incomplete"):
        integration(transport).verify_candidate(candidate)


def test_candidate_check_set_must_equal_configured_policy() -> None:
    transport = FakeGitHub()
    narrowed = MergeCandidateSpec(**{**spec().__dict__, "required_checks": ("lint",)})
    with pytest.raises(GitHubError, match="required_check_policy_mismatch"):
        integration(transport).construct_candidate(narrowed)


def test_merge_uses_exact_cas_and_retry_reconciles_external_success() -> None:
    transport = FakeGitHub()
    github = integration(transport)
    candidate = successful_candidate(transport)

    assert github.merge(
        candidate, pull_request_number=42, pull_request_node_id="PR_node_42"
    ) == MERGE
    assert transport.cas_calls == [(BASE, MERGE)]
    assert transport.target == MERGE

    # Simulates GitHub update success followed by service DB rollback/retry.
    assert github.merge(
        candidate, pull_request_number=42, pull_request_node_id="PR_node_42"
    ) == MERGE
    assert transport.cas_calls == [(BASE, MERGE)]


def test_merge_fails_closed_if_target_is_neither_old_nor_candidate() -> None:
    transport = FakeGitHub()
    candidate = successful_candidate(transport)
    transport.target = ARBITRARY
    with pytest.raises(GitHubTargetMoved, match="target_moved") as raised:
        integration(transport).merge(
            candidate, pull_request_number=42, pull_request_node_id="PR_node_42"
        )
    assert raised.value.observed_target_sha == ARBITRARY
    assert transport.cas_calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", "CLOSED"),
        ("base_sha", ARBITRARY),
        ("head_sha", ARBITRARY),
        ("node_id", "PR_replaced"),
    ],
)
def test_merge_rechecks_exact_open_pr_after_quorum_publish(
    field: str, value: object
) -> None:
    transport = FakeGitHub()
    candidate = successful_candidate(transport)
    transport.after_quorum_publish = lambda: transport.pull_request.__setitem__(field, value)

    with pytest.raises(GitHubError, match="invalid_pull_request_subject"):
        integration(transport).merge(
            candidate, pull_request_number=42, pull_request_node_id="PR_node_42"
        )

    assert transport.cas_calls == []


def test_merge_rechecks_app_bound_ci_after_quorum_publish() -> None:
    transport = FakeGitHub()
    candidate = successful_candidate(transport)

    def fail_check() -> None:
        transport.check_runs[MERGE][0]["conclusion"] = "failure"

    transport.after_quorum_publish = fail_check
    with pytest.raises(GitHubError, match="required_checks_incomplete"):
        integration(transport).merge(
            candidate, pull_request_number=42, pull_request_node_id="PR_node_42"
        )

    assert transport.cas_calls == []


def test_submission_evidence_derives_paths_and_app_bound_checks() -> None:
    transport = FakeGitHub()
    transport.compare_files = [
        {
            "filename": "src/new_name.py",
            "previous_filename": "src/old_name.py",
            "status": "renamed",
        },
        {"filename": "tests/test_example.py", "status": "added"},
    ]
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]
    verified = integration(transport).verify_submission(
        SubmissionVerificationSpec(
            repository=REPOSITORY,
            target_branch="main",
            base_sha=BASE,
            head_sha=HEAD,
            target_sha=BASE,
            required_checks=tuple(CHECK_APPS),
        )
    )

    assert verified.paths == (
        "src/new_name.py",
        "src/old_name.py",
        "tests/test_example.py",
    )
    assert verified.checks == tuple(CHECK_APPS)
    assert verified.evidence[0] == f"github-compare:{BASE}...{HEAD}"


def test_submission_binds_committed_goal_escalations_and_exact_open_pr() -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Ship the exact example change.",
        "scope": [".agents/tasks/0001.json", "src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": ["No public publication."],
        "constraints": ["No destructive operation."],
    }
    transport.task_record = claimed_goal_task(
        goal, escalations=("public_publication",)
    )
    transport.authority_task_record = dict(transport.task_record)
    transport.compare_files.append(
        {"filename": ".agents/tasks/0001.json", "status": "modified"}
    )
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]

    verified = integration(transport).verify_submission(
        SubmissionVerificationSpec(
            repository=REPOSITORY,
            target_branch="main",
            base_sha=BASE,
            head_sha=HEAD,
            target_sha=BASE,
            required_checks=tuple(CHECK_APPS),
            task_id="0001",
            require_pull_request=True,
            claim_authority=service_claim_authority(),
        )
    )

    assert verified.goal_contract == goal
    assert verified.goal_sha256 == goal_digest(goal)
    assert verified.escalation_reasons == ("public_publication",)
    assert verified.coordination_metadata_paths == (".agents/tasks/0001.json",)
    assert verified.pull_request_number == 42
    assert verified.pull_request_node_id == "PR_node_42"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", "CLOSED"),
        ("head_sha", ARBITRARY),
        ("base_sha", ARBITRARY),
        ("target_branch", "release"),
        ("number", 0),
        ("node_id", ""),
    ],
)
def test_goal_submission_rejects_changed_or_closed_pr(field: str, value: object) -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Ship the exact example change.",
        "scope": ["src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": [],
        "constraints": [],
    }
    transport.task_record = claimed_goal_task(goal)
    transport.authority_task_record = dict(transport.task_record)
    transport.pull_request[field] = value
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]
    with pytest.raises(GitHubError, match="invalid_pull_request_subject"):
        integration(transport).verify_submission(
            SubmissionVerificationSpec(
                repository=REPOSITORY,
                target_branch="main",
                base_sha=BASE,
                head_sha=HEAD,
                target_sha=BASE,
                required_checks=tuple(CHECK_APPS),
                task_id="0001",
                require_pull_request=True,
                claim_authority=service_claim_authority(),
            )
        )


def test_committed_goal_rejects_digest_or_escalation_tampering() -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Ship the exact example change.",
        "scope": ["src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": [],
        "constraints": [],
    }
    transport.task_record = claimed_goal_task(goal)
    transport.task_record["goal_sha256"] = "sha256:" + "0" * 64
    transport.task_record["escalation_reasons"] = ["not-a-policy-reason"]
    transport.authority_task_record = dict(transport.task_record)
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]
    request = SubmissionVerificationSpec(
        repository=REPOSITORY,
        target_branch="main",
        base_sha=BASE,
        head_sha=HEAD,
        target_sha=BASE,
        required_checks=tuple(CHECK_APPS),
        task_id="0001",
        require_pull_request=True,
        claim_authority=service_claim_authority(),
    )
    with pytest.raises(GitHubError, match="invalid_task_goal_record"):
        integration(transport).verify_submission(request)
    transport.task_record["goal_sha256"] = goal_digest(goal)
    transport.authority_task_record = dict(transport.task_record)
    with pytest.raises(GitHubError, match="invalid_task_goal_record"):
        integration(transport).verify_submission(request)


def test_task_proposal_establishes_one_new_pending_goal_on_protected_base() -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Ship the exact example change.",
        "scope": [".agents/tasks/0001.json", "src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": ["Do not change governance policy."],
        "constraints": ["Preserve existing API behavior."],
    }
    transport.base_task_record = None
    transport.task_record = pending_goal_task(goal)
    transport.compare_files = [
        {"filename": ".agents/tasks/0001.json", "status": "added"}
    ]
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]

    verified = integration(transport).verify_submission(
        SubmissionVerificationSpec(
            repository=REPOSITORY,
            target_branch="main",
            base_sha=BASE,
            head_sha=HEAD,
            target_sha=BASE,
            required_checks=tuple(CHECK_APPS),
            task_id="0001",
            require_pull_request=True,
            claim_authority=service_claim_authority(),
            submission_kind="task_proposal",
        )
    )

    assert verified.submission_kind == "task_proposal"
    assert verified.paths == (".agents/tasks/0001.json",)
    assert verified.coordination_metadata_paths == verified.paths
    assert verified.goal_contract == goal
    assert verified.goal_sha256 == goal_digest(goal)
    assert integration(transport).verify_task_proposal_metadata(
        repository=REPOSITORY,
        task_id="0001",
        head_sha=HEAD,
        base_sha=BASE,
        claim_authority=service_claim_authority(),
    )["goal_sha256"] == goal_digest(goal)


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        ("mixed", "task_proposal_mixed_changes"),
        ("existing", "task_proposal_already_exists"),
        ("claimed", "invalid_task_proposal_lifecycle"),
        ("symlink", "invalid_task_goal_record"),
        ("stale_authority", "task_proposal_authority_mismatch"),
    ],
)
def test_task_proposal_rejects_mixed_existing_or_mutable_authority(
    mutation: str, error: str
) -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Ship the exact example change.",
        "scope": [".agents/tasks/0001.json", "src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": [],
        "constraints": [],
    }
    transport.base_task_record = None
    transport.task_record = pending_goal_task(goal)
    transport.compare_files = [
        {"filename": ".agents/tasks/0001.json", "status": "added"}
    ]
    authority = service_claim_authority()
    if mutation == "mixed":
        transport.compare_files.append(
            {"filename": "src/example.py", "status": "modified"}
        )
    elif mutation == "existing":
        transport.base_task_record = pending_goal_task(goal)
    elif mutation == "claimed":
        transport.task_record = claimed_goal_task(goal)
    elif mutation == "symlink":
        transport.task_response_type = "symlink"
    elif mutation == "stale_authority":
        authority = service_claim_authority(handoff_commit_sha=ARBITRARY)
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]

    with pytest.raises(GitHubError, match=error):
        integration(transport).verify_submission(
            SubmissionVerificationSpec(
                repository=REPOSITORY,
                target_branch="main",
                base_sha=BASE,
                head_sha=HEAD,
                target_sha=BASE,
                required_checks=tuple(CHECK_APPS),
                task_id="0001",
                require_pull_request=True,
                claim_authority=authority,
                submission_kind="task_proposal",
            )
        )


def test_legacy_claim_is_readable_but_routes_to_human_not_autonomous() -> None:
    transport = FakeGitHub()
    transport.task_record = claimed_legacy_task()
    transport.authority_task_record = dict(transport.task_record)
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]
    request = SubmissionVerificationSpec(
        repository=REPOSITORY,
        target_branch="main",
        base_sha=BASE,
        head_sha=HEAD,
        target_sha=BASE,
        required_checks=tuple(CHECK_APPS),
        task_id="0001",
        require_pull_request=True,
        claim_authority=service_claim_authority(),
    )

    verified = integration(transport).verify_submission(request)

    assert verified.goal_contract is None
    assert verified.goal_sha256 is None
    assert verified.escalation_reasons == ("ambiguous_goal",)
    with pytest.raises(GitHubError, match="legacy_goal_contract_required") as error:
        integration(transport).verify_task_coordination_metadata(
            repository=REPOSITORY,
            task_id="0001",
            head_sha=HEAD,
            base_sha=BASE,
            claim_authority=service_claim_authority(),
        )
    assert error.value.details == {"human_escalation_required": True}


def test_task_coordination_metadata_rejects_extra_task_and_symlink() -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Ship the exact example change.",
        "scope": ["src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": [],
        "constraints": [],
    }
    transport.task_record = claimed_goal_task(goal)
    transport.authority_task_record = dict(transport.task_record)
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]
    request = SubmissionVerificationSpec(
        repository=REPOSITORY,
        target_branch="main",
        base_sha=BASE,
        head_sha=HEAD,
        target_sha=BASE,
        required_checks=tuple(CHECK_APPS),
        task_id="0001",
        require_pull_request=True,
        claim_authority=service_claim_authority(),
    )

    transport.compare_files.extend(
        [
            {"filename": ".agents/tasks/0001.json", "status": "modified"},
            {"filename": ".agents/tasks/0002.json", "status": "modified"},
        ]
    )
    with pytest.raises(GitHubError, match="task_coordination_metadata_mismatch"):
        integration(transport).verify_submission(request)

    transport.compare_files = [
        {"filename": ".agents/tasks/0001.json", "status": "modified"}
    ]
    transport.task_response_type = "symlink"
    with pytest.raises(GitHubError, match="invalid_task_goal_record"):
        integration(transport).verify_submission(request)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("subject", "Unreviewed replacement objective"),
        ("claimed_by", "other-agent"),
        ("runtime", "claude"),
        ("goal_sha256", "sha256:" + "0" * 64),
    ],
)
def test_task_coordination_metadata_rejects_authority_tampering(
    field: str, value: object
) -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Ship the exact example change.",
        "scope": ["src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": [],
        "constraints": [],
    }
    transport.task_record = claimed_goal_task(goal)
    transport.base_task_record = pending_task_from_claim(transport.task_record)
    transport.authority_task_record = dict(transport.task_record)
    transport.task_record[field] = value
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]
    with pytest.raises(
        GitHubError,
        match="(?:task_base_authority_mismatch|task_service_claim_mismatch|invalid_task_goal_record)",
    ):
        integration(transport).verify_submission(
            SubmissionVerificationSpec(
                repository=REPOSITORY,
                target_branch="main",
                base_sha=BASE,
                head_sha=HEAD,
                target_sha=BASE,
                required_checks=tuple(CHECK_APPS),
                task_id="0001",
                require_pull_request=True,
                claim_authority=service_claim_authority(),
            )
        )


@pytest.mark.parametrize("missing", sorted(CLAIM_AUTHORITY_FIELDS))
def test_autonomous_task_requires_complete_service_claim_authority(missing: str) -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Ship the exact example change.",
        "scope": ["src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": [],
        "constraints": [],
    }
    transport.task_record = claimed_goal_task(goal)
    transport.base_task_record = pending_task_from_claim(transport.task_record)
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]
    authority = service_claim_authority()
    del authority[missing]

    with pytest.raises(GitHubError, match="service_claim_authority_required"):
        integration(transport).verify_submission(
            SubmissionVerificationSpec(
                repository=REPOSITORY,
                target_branch="main",
                base_sha=BASE,
                head_sha=HEAD,
                target_sha=BASE,
                required_checks=tuple(CHECK_APPS),
                task_id="0001",
                require_pull_request=True,
                claim_authority=authority,
            )
        )


@pytest.mark.parametrize(
    "authority",
    [
        service_claim_authority(task_id="0002"),
        service_claim_authority(handoff_commit_sha=ARBITRARY),
        service_claim_authority(agent_principal_id="other-agent"),
        service_claim_authority(runtime="claude", vendor="anthropic"),
        service_claim_authority(claimed_at="2026-08-28T08:02:00Z"),
    ],
)
def test_task_receipt_must_match_service_claim_subject(
    authority: Mapping[str, Any],
) -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Ship the exact example change.",
        "scope": ["src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": [],
        "constraints": [],
    }
    transport.task_record = claimed_goal_task(goal)
    transport.base_task_record = pending_task_from_claim(transport.task_record)
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]

    with pytest.raises(GitHubError, match="task_service_claim_mismatch"):
        integration(transport).verify_submission(
            SubmissionVerificationSpec(
                repository=REPOSITORY,
                target_branch="main",
                base_sha=BASE,
                head_sha=HEAD,
                target_sha=BASE,
                required_checks=tuple(CHECK_APPS),
                task_id="0001",
                require_pull_request=True,
                claim_authority=authority,
            )
        )


def test_task_goal_must_be_canonical_on_exact_protected_base() -> None:
    transport = FakeGitHub()
    canonical = {
        "schema_version": "1",
        "objective": "Ship the protected-base goal.",
        "scope": ["src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": [],
        "constraints": [],
    }
    rewritten = {**canonical, "objective": "Writer-rewritten feature goal."}
    transport.base_task_record = pending_task_from_claim(claimed_goal_task(canonical))
    transport.task_record = claimed_goal_task(rewritten)
    transport.authority_task_record = dict(transport.task_record)
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]

    with pytest.raises(GitHubError, match="task_base_authority_mismatch"):
        integration(transport).verify_submission(
            SubmissionVerificationSpec(
                repository=REPOSITORY,
                target_branch="main",
                base_sha=BASE,
                head_sha=HEAD,
                target_sha=BASE,
                required_checks=tuple(CHECK_APPS),
                task_id="0001",
                require_pull_request=True,
                claim_authority=service_claim_authority(),
            )
        )


def test_task_created_only_on_feature_branch_routes_to_human() -> None:
    transport = FakeGitHub()
    goal = {
        "schema_version": "1",
        "objective": "Create and implement a task in one PR.",
        "scope": ["src/example.py"],
        "acceptance_criteria": ["All required checks pass."],
        "non_goals": [],
        "constraints": [],
    }
    transport.base_task_record = None
    transport.task_record = claimed_goal_task(goal)
    transport.authority_task_record = dict(transport.task_record)
    transport.check_runs[HEAD] = [completed_check(name) for name in CHECK_APPS]

    verified = integration(transport).verify_submission(
        SubmissionVerificationSpec(
            repository=REPOSITORY,
            target_branch="main",
            base_sha=BASE,
            head_sha=HEAD,
            target_sha=BASE,
            required_checks=tuple(CHECK_APPS),
            task_id="0001",
            require_pull_request=True,
            claim_authority=service_claim_authority(),
        )
    )

    assert verified.goal_contract is None
    assert verified.escalation_reasons == ("ambiguous_goal",)


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        ({"base_sha": ARBITRARY}, "base_target_mismatch"),
        ({"target_sha": ARBITRARY}, "base_target_mismatch"),
        ({"head_sha": BASE}, "no_changes"),
    ],
)
def test_submission_rejects_mismatched_sha_bindings(
    mutation: Mapping[str, Any], error: str
) -> None:
    transport = FakeGitHub()
    values = {
        "repository": REPOSITORY,
        "target_branch": "main",
        "base_sha": BASE,
        "head_sha": HEAD,
        "target_sha": BASE,
        "required_checks": tuple(CHECK_APPS),
        **mutation,
    }
    with pytest.raises(GitHubError, match=error):
        integration(transport).verify_submission(SubmissionVerificationSpec(**values))


def test_submission_rejects_non_ancestor_empty_or_truncated_compare() -> None:
    transport = FakeGitHub()
    transport.compare_status = "diverged"
    request = SubmissionVerificationSpec(
        repository=REPOSITORY,
        target_branch="main",
        base_sha=BASE,
        head_sha=HEAD,
        target_sha=BASE,
        required_checks=tuple(CHECK_APPS),
    )
    with pytest.raises(GitHubError, match="not_descended"):
        integration(transport).verify_submission(request)

    transport = FakeGitHub()
    transport.compare_files = []
    with pytest.raises(GitHubError, match="missing_or_truncated"):
        integration(transport).verify_submission(request)

    transport = FakeGitHub()
    transport.compare_files = [
        {"filename": f"files/{index}.txt", "status": "added"} for index in range(300)
    ]
    with pytest.raises(GitHubError, match="missing_or_truncated"):
        integration(transport).verify_submission(request)


def test_post_merge_healthy_signal_is_derived_from_exact_app_checks() -> None:
    transport = FakeGitHub()
    transport.target = MERGE
    transport.check_runs[MERGE] = [completed_check(name) for name in CHECK_APPS]

    verified = integration(transport).verify_post_merge_signal(monitor_spec("healthy"))

    assert verified.signal == "healthy"
    assert verified.observed_target_sha == MERGE
    assert verified.checks == tuple(sorted(CHECK_APPS))
    assert verified.evidence[0] == f"github-post-merge-target:{MERGE}"
    assert all(f":app:{GITHUB_ACTIONS_APP_ID}:success" in item for item in verified.evidence[1:])


def test_post_merge_required_ci_failure_requires_expected_app_provenance() -> None:
    transport = FakeGitHub()
    transport.target = MERGE
    transport.check_runs[MERGE] = [
        completed_check(name, conclusion="failure" if name == "project-check" else "success")
        for name in CHECK_APPS
    ]
    verified = integration(transport).verify_post_merge_signal(monitor_spec("required_ci_failure"))
    assert verified.signal == "required_ci_failure"
    assert any(item.endswith("project-check:app:15368:failure") for item in verified.evidence)

    transport.check_runs[MERGE] = [
        completed_check(name) for name in CHECK_APPS if name != "project-check"
    ] + [completed_check("project-check", app_id=999, conclusion="failure")]
    with pytest.raises(GitHubError, match="post_merge_signal_pending"):
        integration(transport).verify_post_merge_signal(monitor_spec("required_ci_failure"))


def test_post_merge_signal_rejects_pending_or_model_mismatch() -> None:
    transport = FakeGitHub()
    transport.target = MERGE
    transport.check_runs[MERGE] = [completed_check(name) for name in CHECK_APPS]
    transport.check_runs[MERGE][0] = {
        "name": "lint",
        "status": "in_progress",
        "conclusion": None,
        "app": {"id": GITHUB_ACTIONS_APP_ID},
    }
    with pytest.raises(GitHubError, match="post_merge_signal_pending"):
        integration(transport).verify_post_merge_signal(monitor_spec("healthy"))

    transport.check_runs[MERGE] = [completed_check(name) for name in CHECK_APPS]
    with pytest.raises(GitHubError, match="post_merge_signal_mismatch"):
        integration(transport).verify_post_merge_signal(monitor_spec("required_ci_failure"))


def test_post_merge_integrity_signal_uses_live_protected_ref() -> None:
    transport = FakeGitHub()
    transport.target = ARBITRARY

    verified = integration(transport).verify_post_merge_signal(
        monitor_spec("protected_branch_integrity_failure")
    )

    assert verified.observed_target_sha == ARBITRARY
    assert verified.checks == ()
    assert verified.evidence == (
        f"github-protected-ref-mismatch:expected:{MERGE}:observed:{ARBITRARY}",
    )
    with pytest.raises(GitHubError, match="post_merge_target_mismatch"):
        integration(transport).verify_post_merge_signal(monitor_spec("healthy"))


def test_github_does_not_claim_deployment_health_authority() -> None:
    transport = FakeGitHub()
    transport.target = MERGE
    with pytest.raises(GitHubError, match="deployment_health_signal_unsupported"):
        integration(transport).verify_post_merge_signal(monitor_spec("deployment_health_threshold"))
