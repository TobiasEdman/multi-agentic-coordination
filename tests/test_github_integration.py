from __future__ import annotations

from typing import Any, Mapping

import pytest

from agentic_task.github_integration import (
    GitHubError,
    GitHubIntegration,
    MergeCandidateSpec,
    PostMergeSignalSpec,
    StagedMergeCandidate,
    SubmissionVerificationSpec,
    branch_protection_payload,
)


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
        if method == "POST" and "/statuses/" in path:
            assert body is not None
            return dict(body)
        if method == "POST" and path.endswith("/check-runs"):
            assert body is not None
            run = {**dict(body), "app": {"id": INTEGRATION_APP_ID}}
            self.check_runs.setdefault(str(body["head_sha"]), []).append(run)
            return run
        raise AssertionError((method, path, body))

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

    assert github.merge(candidate) == MERGE
    assert transport.cas_calls == [(BASE, MERGE)]
    assert transport.target == MERGE

    # Simulates GitHub update success followed by service DB rollback/retry.
    assert github.merge(candidate) == MERGE
    assert transport.cas_calls == [(BASE, MERGE)]


def test_merge_fails_closed_if_target_is_neither_old_nor_candidate() -> None:
    transport = FakeGitHub()
    candidate = successful_candidate(transport)
    transport.target = ARBITRARY
    with pytest.raises(GitHubError, match="target_moved"):
        integration(transport).merge(candidate)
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
