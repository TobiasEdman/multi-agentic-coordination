from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Mapping

import pytest

from agentic_task.github_app import (
    COORDINATION_AUTHOR_PERMISSIONS,
    GITHUB_API_ORIGIN,
    GITHUB_API_VERSION,
    INSTALLATION_PERMISSIONS,
    MERGE_OBSERVER_PERMISSIONS,
    POLICY_VERIFIER_PERMISSIONS,
    GitHubAppTransport,
    HTTPResponse,
)
from agentic_task.github_integration import GitHubError, GitHubTargetMoved


SHA = "a" * 40
MERGE_SHA = "b" * 40
REPOSITORY_NODE_ID = "R_kgDOExampleConsumer"
NOW = 1_787_270_400.0


class MutableClock:
    def __init__(self, value: float = NOW) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class RecordingSender:
    def __init__(self, clock: MutableClock | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.token_number = 0
        self.clock = clock or MutableClock()
        self.public_response = HTTPResponse(
            status=200,
            headers={},
            body=b"{}",
            url=f"{GITHUB_API_ORIGIN}/repos/TobiasEdman/example-consumer/git/ref/heads/main",
        )

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
        max_response_bytes: int,
    ) -> HTTPResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
                "max_response_bytes": max_response_bytes,
            }
        )
        if url.endswith("/app/installations/23/access_tokens"):
            self.token_number += 1
            response = token_response(
                f"installation-{self.token_number}", expires_at=self.clock.value + 3600
            )
            return HTTPResponse(201, {}, json.dumps(response).encode(), url)
        response = self.public_response
        return HTTPResponse(response.status, response.headers, response.body, url)


def token_response(
    token: str = "installation-token",
    *,
    repository_id: int = 1_000_000_001,
    permissions: Mapping[str, str] = INSTALLATION_PERMISSIONS,
    expires_at: float = NOW + 3600,
) -> dict[str, Any]:
    expiry = datetime.fromtimestamp(expires_at, timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "token": token,
        "expires_at": expiry,
        "permissions": dict(permissions),
        "repositories": [
            {
                "id": repository_id,
                "node_id": REPOSITORY_NODE_ID,
                "name": "example-consumer",
            }
        ],
        "repository_selection": "selected",
    }


def make_transport(
    sender: RecordingSender | Any,
    *,
    clock: MutableClock | None = None,
    jwt_encoder: Any = None,
    api_url: str = GITHUB_API_ORIGIN,
    max_response_bytes: int = 1024 * 1024,
    isolated_verification_check: str | None = None,
    access_profile: str = "integration",
    protected_branch: str = "main",
) -> GitHubAppTransport:
    return GitHubAppTransport(
        owner="TobiasEdman",
        repository="example-consumer",
        repository_id=1_000_000_001,
        protected_branch=protected_branch,
        app_id=17,
        installation_id=23,
        private_key_pem="private-key-value",
        isolated_verification_check=isolated_verification_check,
        sender=sender,
        jwt_encoder=jwt_encoder or (lambda payload, key, algorithm: "app-jwt-value"),
        clock=clock or MutableClock(),
        api_url=api_url,
        max_response_bytes=max_response_bytes,
        access_profile=access_profile,
    )


def test_policy_verifier_profile_is_read_only_and_permission_exact() -> None:
    class PolicySender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            call = self.calls[-1]
            if call["url"].endswith("/access_tokens"):
                payload = token_response(permissions=POLICY_VERIFIER_PERMISSIONS)
                return HTTPResponse(201, {}, json.dumps(payload).encode(), call["url"])
            return response

    sender = PolicySender()
    transport = make_transport(sender, access_profile="policy-verifier")
    for suffix in (
        "",
        "/branches/main",
        "/branches/main/protection",
        f"/contents/.agents/agent-governance.json?ref={SHA}",
    ):
        transport.request("GET", f"/repos/TobiasEdman/example-consumer{suffix}")
    exchange = json.loads(sender.calls[0]["body"])
    assert exchange["permissions"] == dict(POLICY_VERIFIER_PERMISSIONS)

    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport.request("POST", "/repos/TobiasEdman/example-consumer/git/refs", body={})
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport.compare_and_swap_protected_ref(before_sha=SHA, after_sha=MERGE_SHA)


def test_operator_comment_profile_denies_all_generic_operations() -> None:
    sender = RecordingSender()
    transport = make_transport(sender, access_profile="operator-comment")
    for method, path, body in (
        ("GET", "/repos/TobiasEdman/example-consumer", None),
        ("POST", "/repos/TobiasEdman/example-consumer/issues/5/comments", {"body": "PASS"}),
        ("POST", "/repos/TobiasEdman/example-consumer/pulls", {}),
        ("POST", "/repos/TobiasEdman/example-consumer/merges", {}),
        ("POST", "/repos/TobiasEdman/example-consumer/git/refs", {}),
        ("POST", "/repos/TobiasEdman/example-consumer/check-runs", {}),
    ):
        with pytest.raises(GitHubError, match="github_request_not_allowed"):
            transport.request(method, path, body=body)
    assert sender.calls == []


def test_merge_observer_profile_can_only_read_exact_historical_subject() -> None:
    class ObserverSender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            call = self.calls[-1]
            if call["url"].endswith("/access_tokens"):
                payload = token_response(permissions=MERGE_OBSERVER_PERMISSIONS)
                return HTTPResponse(201, {}, json.dumps(payload).encode(), call["url"])
            if call["url"].endswith("/graphql"):
                payload = {
                    "data": {
                        "repository": {
                            "id": REPOSITORY_NODE_ID,
                            "databaseId": 1_000_000_001,
                            "pullRequest": {
                                "number": 42,
                                "id": "PR_node_42",
                                "state": "MERGED",
                                "headRefOid": SHA,
                                "baseRefName": "main",
                                "mergedAt": "2026-08-21T12:00:00Z",
                                "mergeCommit": {"oid": MERGE_SHA},
                            },
                        }
                    }
                }
                return HTTPResponse(200, {}, json.dumps(payload).encode(), call["url"])
            return response

    sender = ObserverSender()
    transport = make_transport(sender, access_profile="merge-observer")
    resolved = transport.resolve_merged_pull_request(
        head_sha=SHA,
        target_branch="main",
        pull_request_number=42,
        pull_request_node_id="PR_node_42",
        merge_commit_sha=MERGE_SHA,
    )
    transport.request(
        "GET", f"/repos/TobiasEdman/example-consumer/git/commits/{MERGE_SHA}"
    )

    assert resolved["merge_commit_sha"] == MERGE_SHA
    assert json.loads(sender.calls[0]["body"])["permissions"] == dict(
        MERGE_OBSERVER_PERMISSIONS
    )
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport.request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport.compare_and_swap_protected_ref(before_sha=SHA, after_sha=MERGE_SHA)


def test_token_exchange_is_repository_and_permission_narrowed() -> None:
    sender = RecordingSender()
    captured_jwt: dict[str, Any] = {}

    def encode(payload: Mapping[str, Any], key: str | bytes, algorithm: str) -> str:
        captured_jwt.update(payload)
        captured_jwt["key"] = key
        captured_jwt["algorithm"] = algorithm
        return "app-jwt-value"

    transport = make_transport(sender, jwt_encoder=encode)
    result = transport.request("GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main")

    assert result == {}
    exchange = sender.calls[0]
    assert exchange["method"] == "POST"
    assert exchange["url"] == f"{GITHUB_API_ORIGIN}/app/installations/23/access_tokens"
    assert json.loads(exchange["body"]) == {
        "repository_ids": [1_000_000_001],
        "permissions": {
            "checks": "write",
            "contents": "write",
            "metadata": "read",
            "pull_requests": "read",
            "statuses": "write",
        },
    }
    assert exchange["headers"]["Authorization"] == "Bearer app-jwt-value"
    assert exchange["headers"]["X-GitHub-Api-Version"] == GITHUB_API_VERSION
    assert captured_jwt == {
        "iat": int(NOW) - 60,
        "exp": int(NOW) + 540,
        "iss": "17",
        "key": "private-key-value",
        "algorithm": "RS256",
    }
    assert captured_jwt["exp"] - captured_jwt["iat"] <= 600
    assert sender.calls[1]["headers"]["Authorization"] == "Bearer installation-1"


@pytest.mark.parametrize(
    ("repository_id", "permissions", "expected_code"),
    [
        (999, INSTALLATION_PERMISSIONS, "installation_token_repository_mismatch"),
        (
            1_000_000_001,
            {**INSTALLATION_PERMISSIONS, "administration": "write"},
            "installation_token_permission_mismatch",
        ),
        (
            1_000_000_001,
            {**INSTALLATION_PERMISSIONS, "contents": "read"},
            "installation_token_permission_mismatch",
        ),
        (
            1_000_000_001,
            {
                name: permission
                for name, permission in INSTALLATION_PERMISSIONS.items()
                if name != "pull_requests"
            },
            "installation_token_permission_mismatch",
        ),
    ],
)
def test_token_response_must_match_repo_and_exact_permissions(
    repository_id: int,
    permissions: Mapping[str, str],
    expected_code: str,
) -> None:
    class Sender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            if self.calls[-1]["url"].endswith("/access_tokens"):
                payload = token_response(repository_id=repository_id, permissions=permissions)
                return HTTPResponse(201, {}, json.dumps(payload).encode(), self.calls[-1]["url"])
            return response

    with pytest.raises(GitHubError) as raised:
        make_transport(Sender()).request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    assert raised.value.code == expected_code


def test_installation_token_is_cached_then_rotated_before_expiry() -> None:
    clock = MutableClock()
    sender = RecordingSender(clock)
    transport = make_transport(sender, clock=clock)
    path = "/repos/TobiasEdman/example-consumer/git/ref/heads/main"

    transport.request("GET", path)
    clock.value = NOW + 3299
    transport.request("GET", path)
    assert sender.token_number == 1
    assert sender.calls[-1]["headers"]["Authorization"] == "Bearer installation-1"

    clock.value = NOW + 3300
    transport.request("GET", path)
    assert sender.token_number == 2
    assert sender.calls[-1]["headers"]["Authorization"] == "Bearer installation-2"


def test_non_hour_installation_token_is_rejected() -> None:
    class Sender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            if self.calls[-1]["url"].endswith("/access_tokens"):
                payload = token_response(expires_at=NOW + 600)
                return HTTPResponse(201, {}, json.dumps(payload).encode(), self.calls[-1]["url"])
            return response

    with pytest.raises(GitHubError) as raised:
        make_transport(Sender()).request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    assert raised.value.code == "invalid_installation_token_expiry"


def test_all_repository_selection_is_rejected() -> None:
    class Sender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            if self.calls[-1]["url"].endswith("/access_tokens"):
                payload = token_response()
                payload["repository_selection"] = "all"
                return HTTPResponse(201, {}, json.dumps(payload).encode(), self.calls[-1]["url"])
            return response

    with pytest.raises(GitHubError) as raised:
        make_transport(Sender()).request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    assert raised.value.code == "installation_token_repository_mismatch"


def test_missing_repository_node_id_is_rejected() -> None:
    class Sender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            if self.calls[-1]["url"].endswith("/access_tokens"):
                payload = token_response()
                del payload["repositories"][0]["node_id"]
                return HTTPResponse(201, {}, json.dumps(payload).encode(), self.calls[-1]["url"])
            return response

    with pytest.raises(GitHubError) as raised:
        make_transport(Sender()).request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    assert raised.value.code == "invalid_installation_token_response"


def test_protected_ref_update_uses_fixed_exact_before_oid_mutation() -> None:
    class CASSender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            call = self.calls[-1]
            if call["url"].endswith("/graphql"):
                payload = json.loads(call["body"])
                client_id = payload["variables"]["input"]["clientMutationId"]
                result = {"data": {"updateRefs": {"clientMutationId": client_id}}}
                return HTTPResponse(200, {}, json.dumps(result).encode(), call["url"])
            if call["url"].endswith("/git/ref/heads/main"):
                return HTTPResponse(
                    200,
                    {},
                    json.dumps({"object": {"sha": MERGE_SHA}}).encode(),
                    call["url"],
                )
            return response

    sender = CASSender()
    assert (
        make_transport(sender).compare_and_swap_protected_ref(before_sha=SHA, after_sha=MERGE_SHA)
        == MERGE_SHA
    )
    graph_call = next(call for call in sender.calls if call["url"].endswith("/graphql"))
    assert graph_call["headers"]["Authorization"] == "Bearer installation-1"
    assert json.loads(graph_call["body"]) == {
        "query": (
            "mutation AgenticUpdateRef($input:UpdateRefsInput!){"
            "updateRefs(input:$input){clientMutationId}}"
        ),
        "variables": {
            "input": {
                "clientMutationId": f"agentic-cas-{SHA[:12]}-{MERGE_SHA[:12]}",
                "refUpdates": [
                    {
                        "afterOid": MERGE_SHA,
                        "beforeOid": SHA,
                        "force": False,
                        "name": "refs/heads/main",
                    }
                ],
                "repositoryId": REPOSITORY_NODE_ID,
            }
        },
    }


def test_cas_errors_are_redacted_and_never_report_success() -> None:
    class FailedCASSender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            call = self.calls[-1]
            if call["url"].endswith("/graphql"):
                return HTTPResponse(
                    200,
                    {},
                    b'{"errors":[{"message":"installation-1 private-key-value"}]}',
                    call["url"],
                )
            return response

    with pytest.raises(GitHubError) as raised:
        make_transport(FailedCASSender()).compare_and_swap_protected_ref(
            before_sha=SHA, after_sha=MERGE_SHA
        )
    assert raised.value.code == "github_compare_and_swap_failed"
    rendered = f"{raised.value!s} {raised.value.details!r}"
    assert "installation-1" not in rendered
    assert "private-key-value" not in rendered


class PullSubjectSender(RecordingSender):
    """Keep the PR's frozen base independent of the live target reference."""

    def __init__(self, *, live_base: str = SHA, branch: str = "main") -> None:
        super().__init__()
        self.branch = branch
        self.ref_status = 200
        self.ref_body: Any = {
            "ref": f"refs/heads/{branch}",
            "object": {"type": "commit", "sha": live_base},
        }

    def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
        response = super().__call__(*args, **kwargs)
        call = self.calls[-1]
        if call["url"].endswith("/graphql"):
            result = {
                "data": {
                    "repository": {
                        "id": REPOSITORY_NODE_ID,
                        "databaseId": 1_000_000_001,
                        "pullRequests": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "number": 42,
                                    "id": "PR_node_42",
                                    "state": "OPEN",
                                    "headRefOid": MERGE_SHA,
                                    "baseRefOid": SHA,
                                    "baseRefName": self.branch,
                                }
                            ],
                        },
                    }
                }
            }
            return HTTPResponse(200, {}, json.dumps(result).encode(), call["url"])
        if "/git/ref/heads/" in call["url"]:
            return HTTPResponse(
                self.ref_status, {}, json.dumps(self.ref_body).encode(), call["url"]
            )
        return response


@pytest.mark.parametrize("live_base", [SHA, "c" * 40])
def test_pull_request_resolution_binds_unique_open_exact_subject(live_base: str) -> None:
    sender = PullSubjectSender(live_base=live_base)

    resolved = make_transport(sender).resolve_pull_request(
        head_sha=MERGE_SHA, base_sha=live_base, target_branch="main"
    )
    assert resolved == {
        "number": 42,
        "node_id": "PR_node_42",
        "state": "OPEN",
        "head_sha": MERGE_SHA,
        "base_sha": live_base,
        "target_branch": "main",
    }


def test_pull_request_resolution_reports_live_target_move() -> None:
    sender = PullSubjectSender(live_base="c" * 40)
    with pytest.raises(GitHubTargetMoved) as raised:
        make_transport(sender).resolve_pull_request(
            head_sha=MERGE_SHA, base_sha=SHA, target_branch="main"
        )
    assert raised.value.observed_target_sha == "c" * 40
    assert raised.value.code == "target_moved"


@pytest.mark.parametrize(
    "branch,encoded",
    [("release/0.7", "release%2F0.7"), ("fix/café#%2F", "fix%2Fcaf%C3%A9%23%252F")],
)
def test_pull_request_resolution_reads_exact_encoded_target(branch: str, encoded: str) -> None:
    sender = PullSubjectSender(branch=branch)
    result = make_transport(sender, protected_branch=branch).resolve_pull_request(
        head_sha=MERGE_SHA, base_sha=SHA, target_branch=branch
    )
    assert result["target_branch"] == branch
    assert sender.calls[-1]["method"] == "GET"
    assert sender.calls[-1]["url"].endswith(f"/git/ref/heads/{encoded}")


@pytest.mark.parametrize(
    "response",
    [
        [],
        {},
        {"ref": "refs/heads/other", "object": {"type": "commit", "sha": SHA}},
        {"ref": "refs/tags/main", "object": {"type": "commit", "sha": SHA}},
        {"ref": "refs/heads/main", "object": None},
        {"ref": "refs/heads/main", "object": {"type": "tag", "sha": SHA}},
        {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "short"}},
        {"ref": "refs/heads/main", "object": {"type": "commit", "sha": SHA + "\n"}},
    ],
)
def test_pull_request_resolution_rejects_unusable_live_target(response: Any) -> None:
    sender = PullSubjectSender()
    sender.ref_body = response
    with pytest.raises(GitHubError) as raised:
        make_transport(sender).resolve_pull_request(
            head_sha=MERGE_SHA, base_sha=SHA, target_branch="main"
        )
    assert not isinstance(raised.value, GitHubTargetMoved)


def test_pull_request_resolution_does_not_fall_back_on_ref_read_failure() -> None:
    sender = PullSubjectSender()
    sender.ref_status = 404
    sender.ref_body = {"message": "Not Found"}
    with pytest.raises(GitHubError):
        make_transport(sender).resolve_pull_request(
            head_sha=MERGE_SHA, base_sha=SHA, target_branch="main"
        )


def test_merged_pull_request_resolution_binds_exact_post_cas_subject() -> None:
    class PullSender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            call = self.calls[-1]
            if call["url"].endswith("/graphql"):
                result = {
                    "data": {
                        "repository": {
                            "id": REPOSITORY_NODE_ID,
                            "databaseId": 1_000_000_001,
                            "pullRequest": {
                                "number": 42,
                                "id": "PR_node_42",
                                "state": "MERGED",
                                "headRefOid": SHA,
                                "baseRefName": "main",
                                "mergedAt": "2026-08-21T12:00:00Z",
                                "mergeCommit": {"oid": MERGE_SHA},
                            },
                        }
                    }
                }
                return HTTPResponse(200, {}, json.dumps(result).encode(), call["url"])
            return response

    resolved = make_transport(PullSender()).resolve_merged_pull_request(
        head_sha=SHA,
        target_branch="main",
        pull_request_number=42,
        pull_request_node_id="PR_node_42",
        merge_commit_sha=MERGE_SHA,
    )
    assert resolved == {
        "number": 42,
        "node_id": "PR_node_42",
        "state": "MERGED",
        "head_sha": SHA,
        "target_branch": "main",
        "merge_commit_sha": MERGE_SHA,
        "repository_id": 1_000_000_001,
        "repository_node_id": REPOSITORY_NODE_ID,
        "merged_at": "2026-08-21T12:00:00Z",
    }


@pytest.mark.parametrize(
    "mutation", ["pagination", "duplicate", "duplicate-frozen-base", "repository", "errors"]
)
def test_pull_request_resolution_fails_closed_on_ambiguous_graph_state(
    mutation: str,
) -> None:
    class PullSender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            call = self.calls[-1]
            if not call["url"].endswith("/graphql"):
                return response
            node = {
                "number": 42,
                "id": "PR_node_42",
                "state": "OPEN",
                "headRefOid": MERGE_SHA,
                "baseRefOid": SHA,
                "baseRefName": "main",
            }
            result: dict[str, Any] = {
                "data": {
                    "repository": {
                        "databaseId": 1_000_000_001,
                        "pullRequests": {
                            "pageInfo": {"hasNextPage": mutation == "pagination"},
                            "nodes": [node, dict(node)]
                            if mutation.startswith("duplicate")
                            else [node],
                        },
                    }
                }
            }
            if mutation == "repository":
                result["data"]["repository"]["databaseId"] = 99
            if mutation == "duplicate-frozen-base":
                result["data"]["repository"]["pullRequests"]["nodes"][1]["baseRefOid"] = MERGE_SHA
            if mutation == "errors":
                result["errors"] = [{"message": "partial response"}]
            return HTTPResponse(200, {}, json.dumps(result).encode(), call["url"])

    sender = PullSender()
    with pytest.raises(GitHubError) as raised:
        make_transport(sender).resolve_pull_request(
            head_sha=MERGE_SHA, base_sha=SHA, target_branch="main"
        )
    assert raised.value.code == (
        "pull_request_subject_not_unique"
        if mutation.startswith("duplicate")
        else "invalid_pull_request_subject"
    )
    assert not any("/git/ref/heads/" in call["url"] for call in sender.calls)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main", None),
        (
            "GET",
            "/repos/TobiasEdman/example-consumer/git/ref/heads/agentic-integration%2Fauth-1",
            None,
        ),
        ("GET", f"/repos/TobiasEdman/example-consumer/git/commits/{SHA}", None),
        (
            "GET",
            f"/repos/TobiasEdman/example-consumer/commits/{SHA}"
            "/check-runs?filter=latest&per_page=100",
            None,
        ),
        (
            "GET",
            f"/repos/TobiasEdman/example-consumer/compare/{SHA}...{MERGE_SHA}?per_page=100&page=1",
            None,
        ),
        (
            "POST",
            "/repos/TobiasEdman/example-consumer/git/refs",
            {"ref": "refs/heads/agentic-integration/auth-1", "sha": MERGE_SHA},
        ),
        (
            "POST",
            "/repos/TobiasEdman/example-consumer/merges",
            {
                "base": "agentic-integration/auth-1",
                "head": SHA,
                "commit_message": "Agentic governance candidate: auth-1",
            },
        ),
        (
            "POST",
            f"/repos/TobiasEdman/example-consumer/statuses/{SHA}",
            {
                "state": "success",
                "context": "agent-governance/quorum",
                "description": "Exact-SHA autonomous quorum satisfied",
            },
        ),
        (
            "POST",
            "/repos/TobiasEdman/example-consumer/check-runs",
            {
                "name": "agent-governance/isolated-verification",
                "head_sha": SHA,
                "status": "completed",
                "conclusion": "success",
                "external_id": f"agentic-isolated:auth-1:{'a' * 64}",
                "output": {
                    "title": "Isolated governance verification passed",
                    "summary": f"producer=pilot-runner-v1;output_sha256={'a' * 64}",
                },
            },
        ),
        (
            "DELETE",
            "/repos/TobiasEdman/example-consumer/git/refs/heads/agentic-integration%2Fauth-1",
            None,
        ),
    ],
)
def test_only_integration_endpoints_and_methods_are_allowed(
    method: str, path: str, body: Mapping[str, Any] | None
) -> None:
    sender = RecordingSender()
    transport = make_transport(
        sender,
        isolated_verification_check="agent-governance/isolated-verification",
    )
    transport.request(method, path, body=body)
    assert sender.calls[-1]["url"] == f"{GITHUB_API_ORIGIN}{path}"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/repos/other/example-consumer/git/ref/heads/main", None),
        ("GET", "/repos/TobiasEdman/other/git/ref/heads/main", None),
        ("GET", "/user", None),
        ("PUT", "/repos/TobiasEdman/example-consumer/git/refs/heads/main", {}),
        (
            "GET",
            f"/repos/TobiasEdman/example-consumer/commits/{SHA}/check-runs",
            None,
        ),
        (
            "GET",
            f"/repos/TobiasEdman/example-consumer/commits/{SHA}/check-runs?filter=all&per_page=100",
            None,
        ),
        (
            "PATCH",
            "/repos/TobiasEdman/example-consumer/git/refs/heads/other",
            {"sha": SHA, "force": False},
        ),
        (
            "PATCH",
            "/repos/TobiasEdman/example-consumer/git/refs/heads/main",
            {"sha": SHA, "force": True},
        ),
        (
            "POST",
            "/repos/TobiasEdman/example-consumer/git/refs",
            {"ref": "refs/heads/main", "sha": SHA},
        ),
        (
            "POST",
            "/repos/TobiasEdman/example-consumer/merges",
            {
                "base": "main",
                "head": SHA,
                "commit_message": "Agentic governance candidate: auth-1",
            },
        ),
        (
            "POST",
            "/repos/TobiasEdman/example-consumer/merges",
            {
                "base": "agentic-integration/auth-1",
                "head": "refs/heads/attacker",
                "commit_message": "Agentic governance candidate: auth-1",
            },
        ),
        (
            "POST",
            "/repos/TobiasEdman/example-consumer/merges",
            {
                "base": "agentic-integration/auth-1",
                "head": SHA,
                "commit_message": "Agentic governance candidate: other",
            },
        ),
        ("POST", "/graphql", {"query": "query { viewer { login } }"}),
        ("GET", "https://api.github.com/repos/TobiasEdman/example-consumer", None),
        ("GET", "//evil.example/repos/TobiasEdman/example-consumer", None),
    ],
)
def test_path_method_and_body_denials_happen_before_token_minting(
    method: str, path: str, body: Mapping[str, Any] | None
) -> None:
    sender = RecordingSender()
    with pytest.raises(GitHubError) as raised:
        make_transport(sender).request(method, path, body=body)
    assert raised.value.code == "github_request_not_allowed"
    assert sender.calls == []


@pytest.mark.parametrize(
    "api_url",
    [
        "http://api.github.com",
        "https://github.com",
        "https://api.github.com.evil.example",
        "https://api.github.com:443",
        "https://user@api.github.com",
        "https://api.github.com/v3",
    ],
)
def test_only_exact_github_https_origin_is_accepted(api_url: str) -> None:
    with pytest.raises(ValueError, match="api.github.com"):
        make_transport(RecordingSender(), api_url=api_url)


@pytest.mark.parametrize(
    "owner,repository,branch,message",
    [
        ("acme/widget", "repo", "main", "invalid GitHub repository owner"),
        ("", "repo", "main", "invalid GitHub repository owner"),
        ("owner", "bad name", "main", "invalid GitHub repository name"),
        ("owner", "repo", "", "invalid protected branch"),
        ("owner", "repo", "/main", "invalid protected branch"),
        ("owner", "repo", "main/", "invalid protected branch"),
        ("owner", "repo", "release/../main", "invalid protected branch"),
    ],
)
def test_the_public_target_check_is_the_transports_own(
    owner: str, repository: str, branch: str, message: str
) -> None:
    """``dispatch`` refuses a dry run with the check the transport builds with (PR #8).
    Mutant: a second copy of the rules drifts from the transport's."""
    from agentic_task import github_app

    with pytest.raises(ValueError) as public:
        github_app.validate_repository_target(owner, repository, branch)
    with pytest.raises(ValueError) as built:
        GitHubAppTransport(
            owner=owner, repository=repository, repository_id=1, protected_branch=branch,
            app_id=17, installation_id=23, private_key_pem="private-key-value",
        )
    assert str(public.value) == str(built.value) == message
    assert github_app.validate_repository_target("owner", "repo", "release/1.0") is None


def test_redirect_status_and_effective_url_are_denied() -> None:
    class RedirectSender(RecordingSender):
        def __init__(self, *, effective_url: str | None = None) -> None:
            super().__init__()
            self.effective_url = effective_url

        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            method, url, headers, body, timeout, max_response_bytes = args
            self.calls.append(
                {
                    "method": method,
                    "url": url,
                    "headers": dict(headers),
                    "body": body,
                    "timeout": timeout,
                    "max_response_bytes": max_response_bytes,
                }
            )
            return HTTPResponse(
                302 if self.effective_url is None else 200,
                {"Location": "https://evil.example"},
                b"{}",
                self.effective_url or url,
            )

    with pytest.raises(GitHubError) as status_error:
        make_transport(RedirectSender()).request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    assert status_error.value.code == "github_redirect_denied"

    with pytest.raises(GitHubError) as url_error:
        make_transport(RedirectSender(effective_url="https://evil.example/redirected")).request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    assert url_error.value.code == "github_redirect_denied"


def test_response_size_is_capped_even_for_injected_sender() -> None:
    class LargeSender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            method, url, headers, body, timeout, max_response_bytes = args
            self.calls.append(
                {
                    "method": method,
                    "url": url,
                    "headers": dict(headers),
                    "body": body,
                    "timeout": timeout,
                    "max_response_bytes": max_response_bytes,
                }
            )
            return HTTPResponse(200, {}, b"x" * 1025, url)

    with pytest.raises(GitHubError) as raised:
        make_transport(LargeSender(), max_response_bytes=1024).request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    assert raised.value.code == "github_response_too_large"


def test_404_mapping_and_errors_never_expose_tokens_or_response_bodies() -> None:
    secret_body = "server leaked installation-token and private-key-value"

    class NotFoundSender(RecordingSender):
        def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
            response = super().__call__(*args, **kwargs)
            if not self.calls[-1]["url"].endswith("/access_tokens"):
                return HTTPResponse(404, {}, secret_body.encode(), self.calls[-1]["url"])
            return response

    with pytest.raises(GitHubError) as raised:
        make_transport(NotFoundSender()).request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    assert raised.value.code == "not_found"
    rendered = f"{raised.value!s} {raised.value.details!r}"
    assert "installation-token" not in rendered
    assert "private-key-value" not in rendered
    assert secret_body not in rendered


def test_sender_exception_is_redacted() -> None:
    def failing_sender(*args: Any, **kwargs: Any) -> HTTPResponse:
        raise RuntimeError("app-jwt-value private-key-value")

    with pytest.raises(GitHubError) as raised:
        make_transport(failing_sender).request(
            "GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main"
        )
    assert raised.value.code == "github_transport_failed"
    rendered = f"{raised.value!s} {raised.value.details!r}"
    assert "app-jwt-value" not in rendered
    assert "private-key-value" not in rendered


# --- Coordination authorship profile (task 0010) ---------------------------


class _AuthorSender(RecordingSender):
    """Mint tokens with the coordination-author permission map."""

    def __call__(self, *args: Any, **kwargs: Any) -> HTTPResponse:
        response = super().__call__(*args, **kwargs)
        call = self.calls[-1]
        if call["url"].endswith("/access_tokens"):
            payload = token_response(permissions=COORDINATION_AUTHOR_PERMISSIONS)
            return HTTPResponse(201, {}, json.dumps(payload).encode(), call["url"])
        if call["url"].endswith("/pulls"):
            body = json.dumps({"number": 24, "html_url": "https://example.invalid/pr/24"})
            return HTTPResponse(201, {}, body.encode(), call["url"])
        if call["url"].endswith("/comments"):
            body = json.dumps({"id": 9, "html_url": "https://example.invalid/c/9"})
            return HTTPResponse(201, {}, body.encode(), call["url"])
        return response


def _author_transport(sender: Any) -> GitHubAppTransport:
    return make_transport(sender, access_profile="coordination-author")


def test_coordination_author_permission_map_is_exact() -> None:
    assert dict(COORDINATION_AUTHOR_PERMISSIONS) == {
        "contents": "read",
        "issues": "write",
        "metadata": "read",
        "pull_requests": "write",
    }


def test_coordination_author_opens_pull_request_from_agent_head() -> None:
    sender = _AuthorSender()
    transport = _author_transport(sender)
    response = transport.request(
        "POST",
        "/repos/TobiasEdman/example-consumer/pulls",
        body={
            "title": "task 0010: completed",
            "head": "agent/te/claude/coordination-author",
            "base": "main",
            "body": "Ledger reconciliation.",
        },
    )
    assert response["number"] == 24
    exchange = json.loads(sender.calls[0]["body"])
    assert exchange["permissions"] == dict(COORDINATION_AUTHOR_PERMISSIONS)


def test_coordination_author_posts_issue_comment() -> None:
    sender = _AuthorSender()
    transport = _author_transport(sender)
    response = transport.request(
        "POST",
        "/repos/TobiasEdman/example-consumer/issues/24/comments",
        body={"body": "Coordination note."},
    )
    assert response["id"] == 9


@pytest.mark.parametrize(
    "body",
    [
        {"title": "t", "head": "main", "base": "main", "body": ""},
        {"title": "t", "head": "agentic-integration/x", "base": "main", "body": ""},
        {"title": "t", "head": "agent/te/../main", "base": "main", "body": ""},
        {"title": "t", "head": "agent/te/claude/x", "base": "develop", "body": ""},
        {"title": "t", "head": "agent/te/claude/x", "base": "main"},
        {"title": "t", "head": "agent/te/claude/x", "base": "main", "body": "", "draft": True},
        {"title": "", "head": "agent/te/claude/x", "base": "main", "body": ""},
        {"title": "bad\x00title", "head": "agent/te/claude/x", "base": "main", "body": ""},
    ],
)
def test_coordination_author_rejects_invalid_pull_bodies(body: Mapping[str, Any]) -> None:
    transport = _author_transport(_AuthorSender())
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport.request("POST", "/repos/TobiasEdman/example-consumer/pulls", body=dict(body))


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/repos/TobiasEdman/example-consumer/git/ref/heads/main", None),
        ("POST", "/repos/TobiasEdman/example-consumer/git/refs", {"ref": "x", "sha": SHA}),
        ("POST", "/repos/TobiasEdman/example-consumer/merges", {}),
        ("POST", f"/repos/TobiasEdman/example-consumer/statuses/{SHA}", {}),
        ("POST", "/repos/TobiasEdman/example-consumer/check-runs", {}),
        ("POST", "/repos/TobiasEdman/example-consumer/issues/0/comments", {"body": "x"}),
        ("POST", "/repos/OtherOwner/other-repo/pulls", {"title": "t", "head": "agent/x", "base": "main", "body": ""}),
    ],
)
def test_coordination_author_rejects_integration_surface(
    method: str, path: str, body: Mapping[str, Any] | None
) -> None:
    transport = _author_transport(_AuthorSender())
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport.request(method, path, body=None if body is None else dict(body))


def test_coordination_author_cannot_compare_and_swap() -> None:
    transport = _author_transport(_AuthorSender())
    with pytest.raises(GitHubError):
        transport.compare_and_swap_protected_ref(before_sha=SHA, after_sha=MERGE_SHA)


def test_integration_profile_rejects_authorship_paths() -> None:
    transport = make_transport(RecordingSender())
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport.request(
            "POST",
            "/repos/TobiasEdman/example-consumer/pulls",
            body={"title": "t", "head": "agent/x", "base": "main", "body": ""},
        )
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport.request(
            "POST",
            "/repos/TobiasEdman/example-consumer/issues/24/comments",
            body={"body": "x"},
        )


_ENVELOPE_PATH = "/repos/test-owner/test-repository/issues/7/comments"
_ENVELOPE_URL = GITHUB_API_ORIGIN + _ENVELOPE_PATH
_ENVELOPE_AUTH = "Bearer synthetic-envelope-bearer"
_ENVELOPE_SECRET = "synthetic-envelope-response-secret"


class _EnvelopeSender:
    """Supply raw HTTP evidence; decoding and validation use production code."""

    def __init__(self, response: HTTPResponse) -> None:
        self.response = response
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any) -> HTTPResponse:
        self.calls.append(args)
        return self.response


def _envelope_transport(sender: Any, *, limit: int = 1024) -> Any:
    from agentic_task.github_app import _GitHubJSONTransport

    return _GitHubJSONTransport(sender=sender, timeout=7, max_response_bytes=limit)


def test_json_envelope_retains_link_headers_and_counts_exact_utf8_wire_bytes() -> None:
    raw = '\n { "label": "å🧪", "escaped": "\\u0061", "items": [1, 2] }\n'.encode("utf-8")
    link = f'<{_ENVELOPE_URL}?per_page=100&page=2>; rel="next"'
    sender = _EnvelopeSender(HTTPResponse(
        200, {"Link": link, "x-github-request-id": "synthetic-request"}, raw, _ENVELOPE_URL
    ))
    result = _envelope_transport(sender)._send_json_response(
        "GET", _ENVELOPE_PATH, authorization=_ENVELOPE_AUTH, body=None
    )

    assert result.data == {"label": "å🧪", "escaped": "a", "items": [1, 2]}
    assert result.headers == {"Link": link, "x-github-request-id": "synthetic-request"}
    assert result.response_bytes == len(raw)
    assert result.response_bytes > len(raw.decode("utf-8"))
    assert len(sender.calls) == 1


@pytest.mark.parametrize("status,raw", [(200, b"{}"), (204, b"")])
def test_json_envelope_detaches_headers_from_the_sender_response(status: int, raw: bytes) -> None:
    headers = {"Link": f'<{_ENVELOPE_URL}?page=2>; rel="next"'}
    expected = dict(headers)
    sender = _EnvelopeSender(HTTPResponse(status, headers, raw, _ENVELOPE_URL))
    result = _envelope_transport(sender)._send_json_response(
        "GET", _ENVELOPE_PATH, authorization=_ENVELOPE_AUTH, body=None
    )
    headers["Link"] = "changed after validation"
    headers["Unexpected"] = "new sender-owned header"

    assert result.headers is not headers
    assert result.headers == expected
    assert result.data == {}
    assert result.response_bytes == len(raw)


@pytest.mark.parametrize("status,raw,allow_array,expected", [
    (200, b'{"name":"object","count":2}', False, {"name": "object", "count": 2}),
    (200, '[{"label":"å"}]'.encode("utf-8"), True, [{"label": "å"}]),
    (200, b"[]", True, []),
    (204, b"", False, {}),
])
def test_json_body_wrapper_preserves_objects_arrays_and_empty_204(
    status: int, raw: bytes, allow_array: bool, expected: Any
) -> None:
    sender = _EnvelopeSender(HTTPResponse(status, {"Link": "retained internally"}, raw, _ENVELOPE_URL))
    result = _envelope_transport(sender)._send_json(
        "GET", _ENVELOPE_PATH, authorization=_ENVELOPE_AUTH, body=None, allow_array=allow_array
    )
    assert result == expected
    assert type(result) is type(expected)
    assert len(sender.calls) == 1


@pytest.mark.parametrize("entry_point", ["_send_json", "_send_json_response"])
def test_json_envelope_and_wrapper_preserve_request_encoding_and_version_override(
    entry_point: str,
) -> None:
    sender = _EnvelopeSender(HTTPResponse(200, {}, b"[]", _ENVELOPE_URL))
    result = getattr(_envelope_transport(sender), entry_point)(
        "POST", _ENVELOPE_PATH, authorization=_ENVELOPE_AUTH,
        body={"z": 2, "a": "å"}, allow_array=True, api_version="2022-11-28",
    )
    assert (result.data if entry_point == "_send_json_response" else result) == []
    assert len(sender.calls) == 1
    method, url, headers, body, timeout, limit = sender.calls[0]
    assert method == "POST" and url == _ENVELOPE_URL
    assert headers["Authorization"] == _ENVELOPE_AUTH
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert headers["Content-Type"] == "application/json"
    assert body == b'{"a":"\\u00e5","z":2}'
    assert (timeout, limit) == (7, 1024)


@pytest.mark.parametrize("entry_point", ["_send_json", "_send_json_response"])
@pytest.mark.parametrize("status,headers,raw,url,allow_array,code", [
    pytest.param(200, None, b"{}", _ENVELOPE_URL, False,
                 "invalid_git_host_response", id="headers-not-mapping"),
    pytest.param(200, [(_ENVELOPE_SECRET, "value")], b"{}", _ENVELOPE_URL, False,
                 "invalid_git_host_response", id="headers-pair-list"),
    pytest.param(200, {7: _ENVELOPE_SECRET}, b"{}", _ENVELOPE_URL, False,
                 "invalid_git_host_response", id="header-key-not-string"),
    pytest.param(200, {"Link": [_ENVELOPE_SECRET]}, b"{}", _ENVELOPE_URL, False,
                 "invalid_git_host_response", id="header-value-not-string"),
    pytest.param(302, {"Location": "https://redirect.invalid/" + _ENVELOPE_SECRET},
                 b"{}", _ENVELOPE_URL, False, "github_redirect_denied", id="redirect-status"),
    pytest.param(200, {}, b"{}", "https://redirect.invalid/" + _ENVELOPE_SECRET, False,
                 "github_redirect_denied", id="changed-effective-url"),
    *[
        pytest.param(status, {"X-Secret": _ENVELOPE_SECRET}, _ENVELOPE_SECRET.encode(),
                     _ENVELOPE_URL, False, code, id=f"status-{status}")
        for status, code in (
            (401, "github_authentication_failed"), (403, "github_permission_denied"),
            (404, "not_found"), (409, "github_conflict"),
            (422, "github_invalid_request"), (500, "github_http_error"),
        )
    ],
    pytest.param(200, {}, ('{"leaked":"' + _ENVELOPE_SECRET).encode(), _ENVELOPE_URL,
                 False, "invalid_git_host_response", id="malformed-json"),
    pytest.param(200, {}, b'\xff' + _ENVELOPE_SECRET.encode(), _ENVELOPE_URL,
                 False, "invalid_git_host_response", id="invalid-utf8"),
    pytest.param(200, {}, b"", _ENVELOPE_URL, False,
                 "invalid_git_host_response", id="empty-200"),
    pytest.param(200, {}, b"[]", _ENVELOPE_URL, False,
                 "invalid_git_host_response", id="array-without-opt-in"),
    pytest.param(200, {}, json.dumps(_ENVELOPE_SECRET).encode(), _ENVELOPE_URL, True,
                 "invalid_git_host_response", id="string-with-array-opt-in"),
    pytest.param(200, {}, b"null", _ENVELOPE_URL, True,
                 "invalid_git_host_response", id="null-with-array-opt-in"),
    pytest.param(200, {}, b"true", _ENVELOPE_URL, True,
                 "invalid_git_host_response", id="bool-with-array-opt-in"),
    pytest.param(200, {}, b"7", _ENVELOPE_URL, True,
                 "invalid_git_host_response", id="number-with-array-opt-in"),
    pytest.param(200, {}, (_ENVELOPE_SECRET * 50).encode(), _ENVELOPE_URL, False,
                 "github_response_too_large", id="oversize-before-decoding"),
])
def test_json_envelope_and_wrapper_preserve_refusals_without_secret_echo(
    entry_point: str, status: int, headers: Any, raw: bytes, url: str,
    allow_array: bool, code: str,
) -> None:
    sender = _EnvelopeSender(HTTPResponse(status, headers, raw, url))
    with pytest.raises(GitHubError) as caught:
        getattr(_envelope_transport(sender), entry_point)(
            "GET", _ENVELOPE_PATH, authorization=_ENVELOPE_AUTH,
            body=None, allow_array=allow_array,
        )
    assert caught.value.code == code
    rendered = f"{caught.value!s} {caught.value!r} {caught.value.details!r}"
    assert _ENVELOPE_SECRET not in rendered
    assert _ENVELOPE_AUTH.removeprefix("Bearer ") not in rendered
    assert len(sender.calls) == 1


@pytest.mark.parametrize("entry_point", ["_send_json", "_send_json_response"])
def test_json_envelope_and_wrapper_redact_sender_exceptions_without_retry(entry_point: str) -> None:
    calls = []

    def sender(*args: Any) -> HTTPResponse:
        calls.append(args)
        raise RuntimeError(_ENVELOPE_SECRET + " " + _ENVELOPE_AUTH)

    with pytest.raises(GitHubError) as caught:
        getattr(_envelope_transport(sender), entry_point)(
            "GET", _ENVELOPE_PATH, authorization=_ENVELOPE_AUTH, body=None
        )
    assert caught.value.code == "github_transport_failed"
    rendered = f"{caught.value!s} {caught.value!r} {caught.value.details!r}"
    assert _ENVELOPE_SECRET not in rendered
    assert _ENVELOPE_AUTH.removeprefix("Bearer ") not in rendered
    assert caught.value.__suppress_context__
    assert len(calls) == 1
