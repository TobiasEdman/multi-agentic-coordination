"""Least-privilege GitHub App authentication and REST transport.

The transport is intentionally narrower than a general GitHub client.  It
can mint an installation token for one immutable repository ID and can call
only the endpoints used by :class:`agentic_task.github_integration.GitHubIntegration`.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, fields
from datetime import datetime, timezone
import base64
import binascii
import hashlib
import json
import re
import threading
import time
from typing import Any, Callable, Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from agentic_task.github_integration import GitHubError, GitHubTargetMoved


GITHUB_API_ORIGIN = "https://api.github.com"
GITHUB_API_VERSION = "2026-03-10"
# The post-merge effect read is pinned to the still-supported 2022-11-28
# contract, because 2026-03-10 removed the pull request's result-SHA field
# and the effect read binds the merge result by that identity. Verified
# against primary responses for #113, #116 and #118: present and correct
# under 2022-11-28, absent under 2026-03-10, with merged=true in both. The
# narrow pin is deliberate -- changing the global version would re-contract
# every other request without review -- and the alternative of dropping the
# result binding is refused: an effect read that does not identify the
# commit it produced is not an effect read.
GITHUB_EFFECT_READ_API_VERSION = "2022-11-28"
# Recheck also needs merge_commit_sha to verify the actual test-merge parents.
# The 2026 PR response omits it; pin only this PR read to the supported contract.
GITHUB_RECHECK_READ_API_VERSION = "2022-11-28"
INSTALLATION_PERMISSIONS: Mapping[str, str] = {
    "contents": "write",
    "statuses": "write",
    "checks": "write",
    "metadata": "read",
    "pull_requests": "read",
}
POLICY_VERIFIER_PERMISSIONS: Mapping[str, str] = {
    "administration": "read",
    "contents": "read",
    "metadata": "read",
}
# Task 0010: coordination posts (ledger pull requests, coordination comments)
# authored as the Coordinator app instead of the human whose CLI token the
# session rides.  contents is READ because GitHub's create-pull-request
# endpoint rejects (422) a head branch the token cannot see; write remains
# deliberately excluded, as do checks and statuses — this profile can say
# things, never change git state or verification results.
COORDINATION_AUTHOR_PERMISSIONS: Mapping[str, str] = {
    "contents": "read",
    "issues": "write",
    "metadata": "read",
    "pull_requests": "write",
}

EFFECT_COMMENT_PERMISSIONS: Mapping[str, str] = {
    "issues": "write", "pull_requests": "read", "metadata": "read",
}
# Integration needs contents:write to advance the protected branch and
# pull_requests:write to act on the pull request itself. The transport admits
# exactly one PUT to the bound PR: no ref, check, review or content mutation.
PULL_INTEGRATION_PERMISSIONS: Mapping[str, str] = {
    "contents": "write", "metadata": "read", "pull_requests": "write",
}
# Recheck labels belong to a PR. Live POSTs with issues:write and PR read
# returned 403; request the documented PR-write alternative for that resource.
# No issue-write grant is needed; the transport still permits only the fixed
# ci:recheck cycle on its bound PR, with no content or workflow writes.
PULL_RECHECK_PERMISSIONS: Mapping[str, str] = {
    "contents": "read", "metadata": "read", "pull_requests": "write",
}
PULL_RETARGET_PERMISSIONS: Mapping[str, str] = {
    "contents": "read", "metadata": "read", "pull_requests": "write",
}
# GitHub's update-branch endpoint requires an App to hold contents write on
# the head repository. The transport still admits exactly one PUT to the bound
# PR's update-branch path, pinned by expected_head_sha: no ref, merge, check,
# review or comment mutation is reachable through this profile.
PULL_BRANCH_UPDATE_PERMISSIONS: Mapping[str, str] = {
    "contents": "write", "metadata": "read", "pull_requests": "write",
}
# Use PR write for timeline comments: live publication with PR read returned
# HTTP 403, matching the discrepancy reported in rest-api-description#6994.
# The transport still admits only one comment POST to the bound PR; it cannot
# create/update/merge PRs. The live base GET needs contents:read, never write.
OPERATOR_COMMENT_PERMISSIONS: Mapping[str, str] = {
    "contents": "read", "issues": "write", "metadata": "read", "pull_requests": "write",
}
OPERATOR_PR_PERMISSIONS: Mapping[str, str] = {
    "contents": "read", "metadata": "read", "pull_requests": "write",
}
CLAIM_AUTHORITY_PERMISSIONS: Mapping[str, str] = {
    "contents": "write", "metadata": "read",
}

MERGE_OBSERVER_PERMISSIONS: Mapping[str, str] = {
    "contents": "read", "metadata": "read", "pull_requests": "read",
}


_MAX_JWT_LIFETIME_SECONDS = 10 * 60
_JWT_CLOCK_SKEW_SECONDS = 60
_JWT_FUTURE_LIFETIME_SECONDS = _MAX_JWT_LIFETIME_SECONDS - _JWT_CLOCK_SKEW_SECONDS
_MIN_INSTALLATION_TOKEN_LIFETIME_SECONDS = 50 * 60
_MAX_INSTALLATION_TOKEN_LIFETIME_SECONDS = 61 * 60
_DEFAULT_REFRESH_SECONDS = 5 * 60
_DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024
_DEFAULT_TIMEOUT_SECONDS = 15.0
_SHA_PATTERN = r"[0-9A-Fa-f]{40}(?:[0-9A-Fa-f]{24})?"
_REPOSITORY_COMPONENT = re.compile(r"[A-Za-z0-9_.-]+")
_STAGING_SUFFIX = re.compile(r"[A-Za-z0-9._-]+")
# Coordination authorship may open pull requests only from agent branches
# (branch-per-agent convention: agent/<initials>/<runtime>/<area>-<slug>).
_AGENT_HEAD = re.compile(r"agent/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
_ISSUE_COMMENTS_SUFFIX = re.compile(r"/issues/[1-9][0-9]{0,9}/comments$")
_TITLE_PATTERN = re.compile(r"[^\x00-\x1f\x7f]{1,256}")
_MAX_AUTHOR_BODY_CHARS = 65_536


def validate_repository_target(owner: str, repository: str, protected_branch: str) -> None:
    """Refuse a malformed owner, repository name or protected branch with ``ValueError``.

    The one definition :class:`GitHubAppTransport` builds with, public so a caller
    that reads GitHub before (or without) building a transport refuses the same way.
    """
    if not _REPOSITORY_COMPONENT.fullmatch(owner):
        raise ValueError("invalid GitHub repository owner")
    if not _REPOSITORY_COMPONENT.fullmatch(repository):
        raise ValueError("invalid GitHub repository name")
    if (
        not protected_branch
        or protected_branch.startswith("/")
        or protected_branch.endswith("/")
        or ".." in protected_branch
    ):
        raise ValueError("invalid protected branch")


@dataclass(frozen=True)
class HTTPResponse:
    """Small response envelope used by the injectable HTTPS sender."""

    status: int
    headers: Mapping[str, str]
    body: bytes
    url: str


class HTTPSender(Protocol):
    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
        max_response_bytes: int,
    ) -> HTTPResponse: ...


JWTEncoder = Callable[[Mapping[str, Any], str | bytes, str], str | bytes]
Clock = Callable[[], float]


@dataclass(frozen=True)
class _CachedToken:
    value: str
    expires_at: float
    repository_node_id: str


@dataclass(frozen=True)
class _JSONResponse:
    """Validated JSON with pagination metadata and exact wire-body accounting."""

    data: Any
    headers: Mapping[str, str]
    response_bytes: int


class _GitHubJSONTransport:
    """Shared bounded JSON envelope; no credential acquisition policy."""

    def __init__(
        self, *, sender: HTTPSender | None = None,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        if not 0 < timeout <= 60 or not 1024 <= max_response_bytes <= _DEFAULT_MAX_RESPONSE_BYTES:
            raise ValueError("HTTP transport bounds are outside the safe range")
        self._sender = sender or _default_https_sender
        self._timeout = timeout
        self._max_response_bytes = max_response_bytes

    def _send_json(
        self, method: str, path: str, *, authorization: str,
        body: Mapping[str, Any] | None, allow_array: bool = False,
        api_version: str | None = None,
    ) -> Any:
        return self._send_json_response(
            method, path, authorization=authorization, body=body,
            allow_array=allow_array, api_version=api_version,
        ).data

    def _send_json_response(
        self,
        method: str,
        path: str,
        *,
        authorization: str,
        body: Mapping[str, Any] | None,
        allow_array: bool = False,
        api_version: str | None = None,
    ) -> Any:
        try:
            encoded_body = (
                json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
                if body is not None
                else None
            )
        except (TypeError, ValueError, RecursionError):
            raise GitHubError("invalid_github_request_body") from None

        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": authorization,
            "User-Agent": "multi-agentic-governance/0.6",
            "X-GitHub-Api-Version": api_version or GITHUB_API_VERSION,
        }
        if encoded_body is not None:
            headers["Content-Type"] = "application/json"
        expected_url = f"{GITHUB_API_ORIGIN}{path}"
        try:
            response = self._sender(
                method,
                expected_url,
                headers,
                encoded_body,
                self._timeout,
                self._max_response_bytes,
            )
        except GitHubError:
            raise
        except Exception:
            raise GitHubError(
                "github_transport_failed", details={"method": method, "path": path}
            ) from None

        if not isinstance(response.headers, Mapping) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in response.headers.items()
        ):
            raise GitHubError("invalid_git_host_response")
        if response.url != expected_url:
            raise GitHubError(
                "github_redirect_denied",
                details={"status": response.status, "method": method, "path": path},
            )
        if len(response.body) > self._max_response_bytes:
            raise GitHubError("github_response_too_large", details={"method": method, "path": path})
        if 300 <= response.status < 400:
            raise GitHubError(
                "github_redirect_denied",
                details={"status": response.status, "method": method, "path": path},
            )
        if not 200 <= response.status < 300:
            code = {
                401: "github_authentication_failed",
                403: "github_permission_denied",
                404: "not_found",
                409: "github_conflict",
                422: "github_invalid_request",
            }.get(response.status, "github_http_error")
            raise GitHubError(
                code,
                details={"status": response.status, "method": method, "path": path},
            )
        if not response.body and response.status == 204:
            return _JSONResponse({}, dict(response.headers), 0)
        try:
            decoded = json.loads(response.body)
        except (ValueError, RecursionError):
            raise GitHubError(
                "invalid_git_host_response", details={"method": method, "path": path}
            ) from None
        if not isinstance(decoded, Mapping) and not (allow_array and isinstance(decoded, list)):
            raise GitHubError("invalid_git_host_response", details={"method": method, "path": path})
        return _JSONResponse(decoded, dict(response.headers), len(response.body))


class GitHubAppTransport(_GitHubJSONTransport):
    """Repository-bound installation transport for ``GitHubIntegration``.

    Ordinary profiles keep JWTs and installation tokens internal. The explicit
    claim-authority parent profile may export its narrowed token to a verified
    child; it cannot perform generic repository requests.
    """

    def __init__(
        self,
        *,
        owner: str,
        repository: str,
        repository_id: int,
        protected_branch: str,
        app_id: int | str,
        installation_id: int,
        private_key_pem: str | bytes,
        governance_check: str = "agent-governance/quorum",
        isolated_verification_check: str | None = None,
        sender: HTTPSender | None = None,
        jwt_encoder: JWTEncoder | None = None,
        clock: Clock = time.time,
        api_url: str = GITHUB_API_ORIGIN,
        refresh_seconds: int = _DEFAULT_REFRESH_SECONDS,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
        access_profile: str = "integration",
    ) -> None:
        validate_repository_target(owner, repository, protected_branch)
        if (
            not isinstance(repository_id, int)
            or isinstance(repository_id, bool)
            or repository_id <= 0
        ):
            raise ValueError("repository_id must be a positive integer")
        if (
            not isinstance(installation_id, int)
            or isinstance(installation_id, bool)
            or installation_id <= 0
        ):
            raise ValueError("installation_id must be a positive integer")
        app_id_text = str(app_id)
        if not app_id_text.isdecimal() or int(app_id_text) <= 0:
            raise ValueError("app_id must be a positive integer")
        if not private_key_pem:
            raise ValueError("private_key_pem is required")
        if not governance_check or governance_check != governance_check.strip():
            raise ValueError("governance check is required")
        if not 0 < refresh_seconds < _MIN_INSTALLATION_TOKEN_LIFETIME_SECONDS:
            raise ValueError("refresh_seconds is outside the safe range")
        if not 0 < timeout <= 60:
            raise ValueError("timeout is outside the safe range")
        if not 1024 <= max_response_bytes <= _DEFAULT_MAX_RESPONSE_BYTES:
            raise ValueError("max_response_bytes is outside the safe range")
        if access_profile not in {
            "integration",
            "policy-verifier",
            "coordination-author",
            "effect-comment",
            "merge-observer",
            "claim-authority",
            "operator-comment", "operator-pr",
            "pull-integration", "pull-retarget", "pull-recheck", "pull-branch-update",
        }:
            raise ValueError("GitHub App access profile is unsupported")

        parsed_api = urlsplit(api_url)
        if (
            parsed_api.scheme != "https"
            or parsed_api.hostname != "api.github.com"
            or parsed_api.port is not None
            or parsed_api.username is not None
            or parsed_api.password is not None
            or parsed_api.path not in {"", "/"}
            or parsed_api.query
            or parsed_api.fragment
        ):
            raise ValueError("GitHub API origin must be https://api.github.com")

        self._owner = owner
        self._repository = repository
        self._repository_id = repository_id
        self._protected_branch = protected_branch
        self._app_id = app_id_text
        self._installation_id = installation_id
        self._private_key_pem = private_key_pem
        self._governance_check = governance_check
        if isolated_verification_check is not None and not re.fullmatch(
            r"[^\x00-\x1f\x7f]{1,100}", isolated_verification_check
        ):
            raise ValueError("invalid isolated verification check name")
        if isolated_verification_check == governance_check:
            raise ValueError("isolated verification check must be distinct")
        self._isolated_verification_check = isolated_verification_check
        self._sender = sender or (
            BoundedGitHubSender(max_response_bytes=max_response_bytes)
            if access_profile in {
                "effect-comment", "merge-observer", "claim-authority", "operator-comment",
                "pull-integration", "pull-retarget", "pull-recheck", "pull-branch-update",
            }
            else _default_https_sender
        )
        self._jwt_encoder = jwt_encoder or _default_jwt_encoder
        self._clock = clock
        self._refresh_seconds = refresh_seconds
        self._timeout = timeout
        self._max_response_bytes = (
            min(max_response_bytes, 256 * 1024)
            if access_profile == "claim-authority" else max_response_bytes
        )
        self._access_profile = access_profile
        self._cached_token: _CachedToken | None = None
        self._token_lock = threading.Lock()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        """Make one allowlisted installation request and return its JSON object."""
        normalized_method = method.upper()
        self._validate_repository_request(normalized_method, path, body)
        token = self._installation_token()
        return self._send_json(
            normalized_method,
            path,
            authorization=f"Bearer {token}",
            body=body,
        )

    def require_effect_binding(
        self, *, owner: str, repository: str, repository_id: int,
        repository_node_id: str, publisher_app_id: int,
    ) -> None:
        """Authenticate the configured App and immutable repository identity."""
        if (self._access_profile != "effect-comment" or owner != self._owner
                or repository != self._repository or repository_id != self._repository_id
                or str(publisher_app_id) != self._app_id):
            raise GitHubError("github_effect_binding_mismatch")
        credential = self._installation_credentials()
        if credential.repository_node_id != repository_node_id:
            raise GitHubError("github_effect_binding_mismatch")

    def effect_comment_page(self, number: int, page: int) -> list[Mapping[str, Any]]:
        """Exactly one bounded page; arbitrary list endpoints remain denied."""
        if (self._access_profile != "effect-comment" or type(number) is not int
                or not 0 < number < 10**10 or type(page) is not int or not 1 <= page <= 20):
            raise GitHubError("github_request_not_allowed")
        path = f"/repos/{self._owner}/{self._repository}/issues/{number}/comments?per_page=100&page={page}"
        value = self._send_json("GET", path, authorization=f"Bearer {self._installation_token()}",
                                body=None, allow_array=True)
        if not isinstance(value, list) or len(value) > 100 or not all(isinstance(v, Mapping) for v in value):
            raise GitHubError("invalid_git_host_response")
        return value

    def close(self) -> None:
        if isinstance(self._sender, BoundedGitHubSender):
            self._sender.close()

    def compare_and_swap_protected_ref(
        self,
        *,
        before_sha: str,
        after_sha: str,
    ) -> str:
        """Atomically update the one configured protected ref.

        The generic REST allowlist cannot call GraphQL.  This dedicated method
        emits one fixed ``updateRefs`` mutation whose repository, ref and
        ``beforeOid`` are all service-controlled.
        """

        self._require_integration_profile()
        if (
            not isinstance(before_sha, str)
            or not re.fullmatch(_SHA_PATTERN, before_sha)
            or not isinstance(after_sha, str)
            or not re.fullmatch(_SHA_PATTERN, after_sha)
            or before_sha == after_sha
        ):
            raise GitHubError("github_request_not_allowed")
        credential = self._installation_credentials()
        client_mutation_id = f"agentic-cas-{before_sha[:12]}-{after_sha[:12]}"
        response = self._send_json(
            "POST",
            "/graphql",
            authorization=f"Bearer {credential.value}",
            body={
                "query": (
                    "mutation AgenticUpdateRef($input:UpdateRefsInput!){"
                    "updateRefs(input:$input){clientMutationId}}"
                ),
                "variables": {
                    "input": {
                        "repositoryId": credential.repository_node_id,
                        "refUpdates": [
                            {
                                "name": f"refs/heads/{self._protected_branch}",
                                "beforeOid": before_sha,
                                "afterOid": after_sha,
                                "force": False,
                            }
                        ],
                        "clientMutationId": client_mutation_id,
                    }
                },
            },
        )
        if response.get("errors") is not None:
            raise GitHubError("github_compare_and_swap_failed")
        if set(response) != {"data"}:
            raise GitHubError("invalid_pull_request_subject")
        data = response.get("data")
        update = data.get("updateRefs") if isinstance(data, Mapping) else None
        if not isinstance(update, Mapping) or update.get("clientMutationId") != client_mutation_id:
            raise GitHubError("invalid_git_host_response")
        # GraphQL updateRefs returns no ref object. Read back through the exact
        # REST allowlist before reporting the external side effect as success.
        target = quote(self._protected_branch, safe="")
        observed = self.request(
            "GET",
            f"/repos/{self._owner}/{self._repository}/git/ref/heads/{target}",
        )
        ref_object = observed.get("object")
        observed_sha = ref_object.get("sha") if isinstance(ref_object, Mapping) else None
        if observed_sha != after_sha:
            raise GitHubError("git_host_returned_unexpected_merge_sha")
        return after_sha

    def resolve_pull_request(
        self,
        *,
        head_sha: str,
        base_sha: str,
        target_branch: str,
    ) -> Mapping[str, Any]:
        """Resolve one exact open PR without trusting a client-supplied number."""

        self._require_integration_profile()
        if (
            not isinstance(head_sha, str)
            or re.fullmatch(_SHA_PATTERN, head_sha) is None
            or not isinstance(base_sha, str)
            or re.fullmatch(_SHA_PATTERN, base_sha) is None
            or target_branch != self._protected_branch
        ):
            raise GitHubError("github_request_not_allowed")
        credential = self._installation_credentials()
        response = self._send_json(
            "POST",
            "/graphql",
            authorization=f"Bearer {credential.value}",
            body={
                "query": (
                    "query AgenticPullRequest($owner:String!,$name:String!,$base:String!){"
                    "repository(owner:$owner,name:$name){databaseId pullRequests("
                    "first:50,states:OPEN,baseRefName:$base){pageInfo{hasNextPage}nodes{"
                    "number id state headRefOid baseRefName}}}}"
                ),
                "variables": {
                    "owner": self._owner,
                    "name": self._repository,
                    "base": self._protected_branch,
                },
            },
        )
        if set(response) != {"data"}:
            raise GitHubError("invalid_pull_request_subject")
        data = response.get("data")
        repository = data.get("repository") if isinstance(data, Mapping) else None
        pulls = repository.get("pullRequests") if isinstance(repository, Mapping) else None
        page_info = pulls.get("pageInfo") if isinstance(pulls, Mapping) else None
        nodes = pulls.get("nodes") if isinstance(pulls, Mapping) else None
        if (
            not isinstance(repository, Mapping)
            or repository.get("databaseId") != self._repository_id
            or not isinstance(page_info, Mapping)
            or page_info.get("hasNextPage") is not False
            or not isinstance(nodes, list)
        ):
            raise GitHubError("invalid_pull_request_subject")
        matches = [
            node
            for node in nodes
            if isinstance(node, Mapping)
            and node.get("state") == "OPEN"
            and node.get("headRefOid") == head_sha
            and node.get("baseRefName") == target_branch
        ]
        if len(matches) != 1:
            raise GitHubError("pull_request_subject_not_unique")
        pull = matches[0]
        number = pull.get("number")
        node_id = pull.get("id")
        if (
            not isinstance(number, int)
            or isinstance(number, bool)
            or number <= 0
            or not isinstance(node_id, str)
            or not node_id
        ):
            raise GitHubError("invalid_pull_request_subject")
        # baseRefOid can retain a PR's historical base after its target moves.
        # Resolve identity by head and branch, then validate the live base via
        # the existing exact-ref allowlist. A move must reach the service's
        # typed recovery path rather than masquerade as a missing PR.
        target = quote(target_branch, safe="")
        observed = self.request(
            "GET", f"/repos/{self._owner}/{self._repository}/git/ref/heads/{target}"
        )
        ref_object = observed.get("object")
        observed_sha = ref_object.get("sha") if isinstance(ref_object, Mapping) else None
        if (
            observed.get("ref") != f"refs/heads/{target_branch}"
            or not isinstance(ref_object, Mapping)
            or ref_object.get("type") != "commit"
            or not isinstance(observed_sha, str)
            or re.fullmatch(_SHA_PATTERN, observed_sha) is None
        ):
            raise GitHubError("invalid_pull_request_subject")
        if observed_sha != base_sha:
            raise GitHubTargetMoved(observed_sha)
        return {
            "number": number,
            "node_id": node_id,
            "state": "OPEN",
            "head_sha": head_sha,
            "base_sha": base_sha,
            "target_branch": target_branch,
        }

    def resolve_merged_pull_request(
        self,
        *,
        head_sha: str,
        target_branch: str,
        pull_request_number: int,
        pull_request_node_id: str,
        merge_commit_sha: str,
    ) -> Mapping[str, Any]:
        """Resolve one exact merged PR for post-CAS response reconciliation."""

        self._require_merge_subject_reader_profile()
        if (
            not isinstance(head_sha, str)
            or re.fullmatch(_SHA_PATTERN, head_sha) is None
            or target_branch != self._protected_branch
            or not isinstance(pull_request_number, int)
            or isinstance(pull_request_number, bool)
            or pull_request_number <= 0
            or not isinstance(pull_request_node_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_=-]{4,128}", pull_request_node_id)
            or not isinstance(merge_commit_sha, str)
            or re.fullmatch(_SHA_PATTERN, merge_commit_sha) is None
        ):
            raise GitHubError("github_request_not_allowed")
        credential = self._installation_credentials()
        response = self._send_json(
            "POST",
            "/graphql",
            authorization=f"Bearer {credential.value}",
            body={
                "query": (
                    "query AgenticMergedPullRequest($owner:String!,$name:String!,$number:Int!){"
                    "repository(owner:$owner,name:$name){id databaseId pullRequest(number:$number){"
                    "number id state headRefOid baseRefName mergedAt mergeCommit{oid}}}}"
                ),
                "variables": {
                    "owner": self._owner,
                    "name": self._repository,
                    "number": pull_request_number,
                },
            },
        )
        if set(response) != {"data"}:
            raise GitHubError("invalid_pull_request_subject")
        data = response.get("data")
        repository = data.get("repository") if isinstance(data, Mapping) else None
        pull = repository.get("pullRequest") if isinstance(repository, Mapping) else None
        merge_commit = pull.get("mergeCommit") if isinstance(pull, Mapping) else None
        merged_at = pull.get("mergedAt") if isinstance(pull, Mapping) else None
        try:
            parsed_merged_at = datetime.fromisoformat(merged_at.replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            parsed_merged_at = None
        if (
            not isinstance(repository, Mapping)
            or repository.get("databaseId") != self._repository_id
            or repository.get("id") != credential.repository_node_id
            or not isinstance(pull, Mapping)
            or pull.get("number") != pull_request_number
            or pull.get("id") != pull_request_node_id
            or pull.get("state") != "MERGED"
            or pull.get("headRefOid") != head_sha
            or pull.get("baseRefName") != target_branch
            or not isinstance(merge_commit, Mapping)
            or merge_commit.get("oid") != merge_commit_sha
            or not isinstance(merged_at, str)
            or not merged_at.endswith("Z")
            or parsed_merged_at is None
            or parsed_merged_at.utcoffset() is None
            or parsed_merged_at.utcoffset().total_seconds() != 0
        ):
            raise GitHubError("invalid_pull_request_subject")
        return {
            "number": pull_request_number,
            "node_id": pull_request_node_id,
            "state": "MERGED",
            "head_sha": head_sha,
            "target_branch": target_branch,
            "merge_commit_sha": merge_commit_sha,
            "repository_id": repository["databaseId"],
            "repository_node_id": repository["id"],
            "merged_at": merged_at,
        }

    def _installation_token(self) -> str:
        return self._installation_credentials().value

    def mint_claim_authority_token(self) -> Mapping[str, Any]:
        """Parent-only export for the verified operator's private stdout pipe.

        The caller must keep this secret in memory and revoke it in finally.
        Ordinary request() and all other profile operations remain unavailable.
        """
        if self._access_profile != "claim-authority":
            raise GitHubError("github_request_not_allowed")
        credential = self._installation_credentials()
        try:
            if not _valid_bearer(credential.value):
                raise GitHubError("invalid_installation_token_response")
            repository = self._send_json(
                "GET", f"/repos/{self._owner}/{self._repository}",
                authorization=f"Bearer {credential.value}", body=None,
            )
            if (type(repository.get("id")) is not int
                    or repository["id"] != self._repository_id
                    or repository.get("node_id") != credential.repository_node_id
                    or not isinstance(repository.get("full_name"), str)
                    or repository["full_name"].casefold() != f"{self._owner}/{self._repository}".casefold()):
                raise GitHubError("installation_token_repository_mismatch")
        except GitHubError:
            self._cached_token = None
            try:
                self.revoke_claim_authority_token(credential.value)
            except GitHubError:
                pass  # expiry covers failed revocation; preserve the binding error
            raise
        return {
            "token": credential.value,
            "repository_id": self._repository_id,
            "repository_node_id": credential.repository_node_id,
            "app_id": int(self._app_id),
            "expires_at": datetime.fromtimestamp(
                credential.expires_at, timezone.utc
            ).isoformat().replace("+00:00", "Z"),
        }

    def revoke_claim_authority_token(self, token: str) -> None:
        """Parent-only revocation; never part of the fixed child's allowlist."""
        if self._access_profile != "claim-authority" or not _valid_bearer(token):
            raise GitHubError("github_request_not_allowed")
        self._cached_token = None
        revoke_claim_authority_token(token, sender=self._sender, timeout=self._timeout)

    def _installation_credentials(self) -> _CachedToken:
        now = self._clock()
        cached = self._cached_token
        if cached is not None and now < cached.expires_at - self._refresh_seconds:
            return cached

        with self._token_lock:
            now = self._clock()
            cached = self._cached_token
            if cached is not None and now < cached.expires_at - self._refresh_seconds:
                return cached
            refreshed = self._exchange_installation_token(now)
            self._cached_token = refreshed
            return refreshed

    def _exchange_installation_token(self, now: float) -> _CachedToken:
        issued_at = int(now) - _JWT_CLOCK_SKEW_SECONDS
        expires_at = int(now) + _JWT_FUTURE_LIFETIME_SECONDS
        jwt_value = self._jwt_encoder(
            {"iat": issued_at, "exp": expires_at, "iss": self._app_id},
            self._private_key_pem,
            "RS256",
        )
        if isinstance(jwt_value, bytes):
            jwt_value = jwt_value.decode("ascii")
        if not isinstance(jwt_value, str) or not jwt_value:
            raise GitHubError("invalid_app_jwt")

        path = f"/app/installations/{self._installation_id}/access_tokens"
        response = self._send_json(
            "POST",
            path,
            authorization=f"Bearer {jwt_value}",
            body={
                "repository_ids": [self._repository_id],
                "permissions": dict(self._installation_permissions()),
            },
        )
        try:
            return self._verify_installation_token_response(response, now)
        except GitHubError:
            # A rejected envelope can still contain an active token minted by
            # GitHub. The parent has not exported it, so it owns cleanup here.
            if self._access_profile == "claim-authority" and _valid_bearer(response.get("token")):
                try:
                    self.revoke_claim_authority_token(str(response["token"]))
                except GitHubError:
                    pass  # do not hide the original validation failure
            raise

    def _verify_installation_token_response(
        self, response: Mapping[str, Any], now: float
    ) -> _CachedToken:
        token = response.get("token")
        if not isinstance(token, str) or not token:
            raise GitHubError("invalid_installation_token_response")

        expiry_text = response.get("expires_at")
        if not isinstance(expiry_text, str):
            raise GitHubError("invalid_installation_token_response")
        try:
            expiry = datetime.fromisoformat(expiry_text.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                raise ValueError
            expiry_epoch = expiry.timestamp()
        except (OverflowError, ValueError):
            raise GitHubError("invalid_installation_token_response") from None
        lifetime = expiry_epoch - now
        if not (
            _MIN_INSTALLATION_TOKEN_LIFETIME_SECONDS
            <= lifetime
            <= _MAX_INSTALLATION_TOKEN_LIFETIME_SECONDS
        ):
            raise GitHubError("invalid_installation_token_expiry")

        permissions = response.get("permissions")
        if not isinstance(permissions, Mapping) or dict(permissions) != dict(
            self._installation_permissions()
        ):
            raise GitHubError("installation_token_permission_mismatch")

        repositories = response.get("repositories")
        if not isinstance(repositories, list) or len(repositories) != 1:
            raise GitHubError("installation_token_repository_mismatch")
        repository = repositories[0]
        if not isinstance(repository, Mapping) or repository.get("id") != self._repository_id:
            raise GitHubError("installation_token_repository_mismatch")
        repository_node_id = repository.get("node_id")
        if not isinstance(repository_node_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_=\-]{4,128}", repository_node_id
        ):
            raise GitHubError("invalid_installation_token_response")
        selection = response.get("repository_selection")
        if selection is not None and selection != "selected":
            raise GitHubError("installation_token_repository_mismatch")
        return _CachedToken(
            value=token,
            expires_at=expiry_epoch,
            repository_node_id=repository_node_id,
        )

    def _validate_repository_request(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None,
    ) -> None:
        parsed = urlsplit(path)
        if not path.startswith("/") or parsed.scheme or parsed.netloc or parsed.fragment:
            raise GitHubError("github_request_not_allowed")

        repo_prefix = f"/repos/{self._owner}/{self._repository}"
        if self._access_profile in {
            "claim-authority", "operator-comment", "operator-pr", "pull-integration", "pull-retarget",
            "pull-recheck", "pull-branch-update",
        }:
            # This App profile only mints/revokes. The child API is deliberately
            # on a separate class with no key or token-refresh path.
            raise GitHubError("github_request_not_allowed")
        if self._access_profile == "policy-verifier":
            policy_rules = (
                re.compile(re.escape(repo_prefix)),
                re.compile(
                    rf"{re.escape(repo_prefix)}/branches/{re.escape(self._protected_branch)}"
                ),
                re.compile(
                    rf"{re.escape(repo_prefix)}/branches/{re.escape(self._protected_branch)}/protection"
                ),
                re.compile(
                    rf"{re.escape(repo_prefix)}/contents/\.agents/agent-governance\.json\?ref={_SHA_PATTERN}"
                ),
            )
            if method != "GET" or body is not None or not any(
                rule.fullmatch(path) for rule in policy_rules
            ):
                raise GitHubError("github_request_not_allowed")
            return
        if self._access_profile == "effect-comment":
            rules = (
                ("GET", re.compile(rf"{re.escape(repo_prefix)}/pulls/[1-9][0-9]{{0,9}}")),
                ("GET", re.compile(rf"{re.escape(repo_prefix)}/issues/comments/[1-9][0-9]*")),
                ("POST", re.compile(rf"{re.escape(repo_prefix)}/issues/[1-9][0-9]{{0,9}}/comments")),
            )
            if not any(candidate == method and pattern.fullmatch(path) for candidate, pattern in rules):
                raise GitHubError("github_request_not_allowed")
            self._validate_request_body(method, path, body)
            return
        if self._access_profile == "merge-observer":
            rule = re.compile(rf"{re.escape(repo_prefix)}/git/commits/{_SHA_PATTERN}")
            if method != "GET" or body is not None or rule.fullmatch(path) is None:
                raise GitHubError("github_request_not_allowed")
            return
        if self._access_profile == "coordination-author":
            author_rules: tuple[tuple[str, re.Pattern[str]], ...] = (
                ("POST", re.compile(rf"{re.escape(repo_prefix)}/pulls")),
                (
                    "POST",
                    re.compile(rf"{re.escape(repo_prefix)}/issues/[1-9][0-9]{{0,9}}/comments"),
                ),
            )
            if not any(
                candidate == method and pattern.fullmatch(path)
                for candidate, pattern in author_rules
            ):
                raise GitHubError("github_request_not_allowed")
            self._validate_request_body(method, path, body)
            return
        target = quote(self._protected_branch, safe="")
        staging = r"agentic-integration%2F[A-Za-z0-9._-]+"
        checks_query = r"\?filter=latest&per_page=100"
        compare_query = r"\?per_page=100&page=1"
        rules: tuple[tuple[str, re.Pattern[str]], ...] = (
            ("GET", re.compile(rf"{re.escape(repo_prefix)}/git/ref/heads/{re.escape(target)}")),
            ("GET", re.compile(rf"{re.escape(repo_prefix)}/git/ref/heads/{staging}")),
            ("GET", re.compile(rf"{re.escape(repo_prefix)}/git/commits/{_SHA_PATTERN}")),
            (
                "GET",
                re.compile(
                    rf"{re.escape(repo_prefix)}/commits/{_SHA_PATTERN}/check-runs{checks_query}"
                ),
            ),
            (
                "GET",
                re.compile(
                    rf"{re.escape(repo_prefix)}/compare/{_SHA_PATTERN}\.\.\.{_SHA_PATTERN}{compare_query}"
                ),
            ),
            (
                "GET",
                re.compile(
                    rf"{re.escape(repo_prefix)}/contents/\.agents/tasks/[0-9]{{4}}\.json\?ref={_SHA_PATTERN}"
                ),
            ),
            ("POST", re.compile(rf"{re.escape(repo_prefix)}/git/refs")),
            ("POST", re.compile(rf"{re.escape(repo_prefix)}/merges")),
            ("POST", re.compile(rf"{re.escape(repo_prefix)}/check-runs")),
            ("POST", re.compile(rf"{re.escape(repo_prefix)}/statuses/{_SHA_PATTERN}")),
            ("DELETE", re.compile(rf"{re.escape(repo_prefix)}/git/refs/heads/{staging}")),
        )
        if not any(candidate == method and pattern.fullmatch(path) for candidate, pattern in rules):
            raise GitHubError("github_request_not_allowed")
        self._validate_request_body(method, path, body)

    def _installation_permissions(self) -> Mapping[str, str]:
        if self._access_profile == "operator-pr":
            return OPERATOR_PR_PERMISSIONS
        if self._access_profile == "operator-comment":
            return OPERATOR_COMMENT_PERMISSIONS
        if self._access_profile == "pull-recheck":
            return PULL_RECHECK_PERMISSIONS
        if self._access_profile == "pull-retarget":
            return PULL_RETARGET_PERMISSIONS
        if self._access_profile == "pull-branch-update":
            return PULL_BRANCH_UPDATE_PERMISSIONS
        if self._access_profile == "pull-integration":
            return PULL_INTEGRATION_PERMISSIONS
        if self._access_profile == "claim-authority":
            return CLAIM_AUTHORITY_PERMISSIONS
        if self._access_profile == "effect-comment":
            return EFFECT_COMMENT_PERMISSIONS
        if self._access_profile == "merge-observer":
            return MERGE_OBSERVER_PERMISSIONS
        if self._access_profile == "policy-verifier":
            return POLICY_VERIFIER_PERMISSIONS
        if self._access_profile == "coordination-author":
            return COORDINATION_AUTHOR_PERMISSIONS
        return INSTALLATION_PERMISSIONS

    def _require_integration_profile(self) -> None:
        if self._access_profile != "integration":
            raise GitHubError("github_request_not_allowed")

    def _require_merge_subject_reader_profile(self) -> None:
        if self._access_profile not in {"integration", "merge-observer"}:
            raise GitHubError("github_request_not_allowed")

    def _validate_request_body(
        self, method: str, path: str, body: Mapping[str, Any] | None
    ) -> None:
        if method in {"GET", "DELETE"}:
            if body is not None:
                raise GitHubError("github_request_not_allowed")
            return

        if method == "POST" and path.endswith("/git/refs"):
            if not isinstance(body, Mapping) or set(body) != {"ref", "sha"}:
                raise GitHubError("github_request_not_allowed")
            ref = body.get("ref")
            sha = body.get("sha")
            prefix = "refs/heads/agentic-integration/"
            if (
                not isinstance(ref, str)
                or not ref.startswith(prefix)
                or not _STAGING_SUFFIX.fullmatch(ref.removeprefix(prefix))
                or not isinstance(sha, str)
                or not re.fullmatch(_SHA_PATTERN, sha)
            ):
                raise GitHubError("github_request_not_allowed")
            return

        if method == "POST" and path.endswith("/merges"):
            if not isinstance(body, Mapping) or set(body) != {
                "base",
                "head",
                "commit_message",
            }:
                raise GitHubError("github_request_not_allowed")
            base = body.get("base")
            head = body.get("head")
            commit_message = body.get("commit_message")
            prefix = "agentic-integration/"
            if (
                not isinstance(base, str)
                or not base.startswith(prefix)
                or not _STAGING_SUFFIX.fullmatch(base.removeprefix(prefix))
                or not isinstance(head, str)
                or not re.fullmatch(_SHA_PATTERN, head)
                or commit_message != f"Agentic governance candidate: {base.removeprefix(prefix)}"
            ):
                raise GitHubError("github_request_not_allowed")
            return

        if method == "POST" and "/statuses/" in path:
            if not isinstance(body, Mapping) or set(body) != {
                "state",
                "context",
                "description",
            }:
                raise GitHubError("github_request_not_allowed")
            if (
                body.get("state") != "success"
                or body.get("context") != self._governance_check
                or not isinstance(body.get("description"), str)
            ):
                raise GitHubError("github_request_not_allowed")
            return

        if method == "POST" and path.endswith("/check-runs"):
            if (
                self._isolated_verification_check is None
                or not isinstance(body, Mapping)
                or set(body)
                != {
                    "name",
                    "head_sha",
                    "status",
                    "conclusion",
                    "external_id",
                    "output",
                }
            ):
                raise GitHubError("github_request_not_allowed")
            output = body.get("output")
            if (
                body.get("name") != self._isolated_verification_check
                or not isinstance(body.get("head_sha"), str)
                or not re.fullmatch(_SHA_PATTERN, str(body["head_sha"]))
                or body.get("status") != "completed"
                or body.get("conclusion") != "success"
                or not isinstance(body.get("external_id"), str)
                or not re.fullmatch(
                    r"agentic-isolated:[A-Za-z0-9][A-Za-z0-9._-]{0,79}:[0-9a-f]{64}",
                    str(body["external_id"]),
                )
                or not isinstance(output, Mapping)
                or set(output) != {"title", "summary"}
                or output.get("title") != "Isolated governance verification passed"
                or not isinstance(output.get("summary"), str)
                or not re.fullmatch(
                    r"producer=[A-Za-z0-9][A-Za-z0-9._:-]{0,127};output_sha256=[0-9a-f]{64}",
                    str(output["summary"]),
                )
            ):
                raise GitHubError("github_request_not_allowed")
            return

        if method == "POST" and path.endswith("/pulls"):
            if not isinstance(body, Mapping) or set(body) != {"title", "head", "base", "body"}:
                raise GitHubError("github_request_not_allowed")
            title = body.get("title")
            head = body.get("head")
            base = body.get("base")
            text = body.get("body")
            if (
                not isinstance(title, str)
                or not _TITLE_PATTERN.fullmatch(title)
                or not isinstance(head, str)
                or not _AGENT_HEAD.fullmatch(head)
                or ".." in head
                or base != self._protected_branch
                or not isinstance(text, str)
                or len(text) > _MAX_AUTHOR_BODY_CHARS
                or "\x00" in text
            ):
                raise GitHubError("github_request_not_allowed")
            return

        if method == "POST" and _ISSUE_COMMENTS_SUFFIX.search(path):
            if not isinstance(body, Mapping) or set(body) != {"body"}:
                raise GitHubError("github_request_not_allowed")
            text = body.get("body")
            if (
                not isinstance(text, str)
                or not 1 <= len(text) <= _MAX_AUTHOR_BODY_CHARS
                or "\x00" in text
            ):
                raise GitHubError("github_request_not_allowed")
            return

        raise GitHubError("github_request_not_allowed")



@dataclass(frozen=True)
class OperatorCommentTarget:
    """Operator expectations, checked against authenticated GitHub observations.

    This is publication authority for exact body bytes, not evidence of the
    reviewer's runtime or independence. Fork PRs are deliberately unsupported.
    """

    owner: str
    repository: str
    repository_id: int
    repository_node_id: str
    pr_number: int
    pr_node_id: str
    head_ref: str
    head_sha: str
    base_ref: str
    base_sha: str
    app_id: int
    app_node_id: str
    app_slug: str
    installation_id: int
    bot_id: int
    bot_node_id: str

    def __post_init__(self) -> None:
        for name in ("repository_id", "pr_number", "app_id", "installation_id", "bot_id"):
            value = getattr(self, name)
            if type(value) is not int or not 0 < value < 10**10:
                raise ValueError("invalid operator comment identifier")
        for name in ("repository_node_id", "pr_node_id", "app_node_id", "bot_node_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", value):
                raise ValueError("invalid operator comment node identifier")
        for name in ("owner", "repository"):
            value = getattr(self, name)
            if (not isinstance(value, str) or value in {".", ".."}
                    or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value)):
                raise ValueError("invalid operator comment repository")
        for name in ("head_sha", "base_sha"):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
                raise ValueError("invalid operator comment SHA")
        for name in ("head_ref", "base_ref"):
            value = getattr(self, name)
            if (not isinstance(value, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}", value)
                    or any(part in value for part in ("..", "//", ".lock"))
                    or value.endswith(("/", "."))):
                raise ValueError("unsupported operator comment ref")
        if (not isinstance(self.app_slug, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", self.app_slug)):
            raise ValueError("invalid operator comment App slug")

    @property
    def prefix(self) -> str:
        return f"/repos/{self.owner}/{self.repository}"

    @property
    def bot_login(self) -> str:
        return self.app_slug + "[bot]"


class OperatorCommentTransport(GitHubAppTransport):
    """One mint and at most one POST to one prevalidated PR per invocation.

    Generic requests are denied by the base profile. Only these fixed methods
    reach the API. No automatic credential refresh, HTTP retry, PR creation,
    review, check, ref or merge mutation is available.
    """

    def __init__(self, target: OperatorCommentTarget, body: str, *,
                 private_key_pem: bytes, sender: HTTPSender | None = None,
                 jwt_encoder: JWTEncoder | None = None, clock: Clock = time.time) -> None:
        if (not isinstance(target, OperatorCommentTarget) or not isinstance(body, str)
                or not body.strip() or "\x00" in body or len(body.encode("utf-8")) > 48_000):
            raise ValueError("invalid operator comment payload")
        super().__init__(
            owner=target.owner, repository=target.repository,
            repository_id=target.repository_id, protected_branch=target.base_ref,
            app_id=target.app_id, installation_id=target.installation_id,
            private_key_pem=private_key_pem, sender=sender, jwt_encoder=jwt_encoder,
            clock=clock, access_profile="operator-comment", timeout=5,
        )
        self.target, self.body = target, body
        self.post_attempted = False
        self.observed_comment_id: int | None = None
        self._observed_artifact: dict[str, Any] | None = None
        self._operator_token: str | None = None
        self._operator_credential: _CachedToken | None = None
        self._operator_started = False
        self._operator_ready = False
        self.cleanup_state = "not_needed"

    @property
    def observed_artifact(self) -> dict[str, Any] | None:
        """Detached exact-ID GET readback for canonical carrier validation.

        This is evidence only; it is not a gate result or fresh merge authority.
        """
        return deepcopy(self._observed_artifact)

    def open_publisher(self) -> None:
        if self._operator_started:
            raise GitHubError("operator_comment_already_started")
        self._operator_started = True
        target = self.target
        now = self._clock()
        jwt_value = self._jwt_encoder(
            {"iat": int(now) - _JWT_CLOCK_SKEW_SECONDS,
             "exp": int(now) + _JWT_FUTURE_LIFETIME_SECONDS, "iss": str(target.app_id)},
            self._private_key_pem, "RS256",
        )
        if isinstance(jwt_value, bytes):
            jwt_value = jwt_value.decode("ascii")
        if not _valid_bearer(jwt_value):
            raise GitHubError("invalid_app_jwt")
        app = self._send_json("GET", "/app", authorization=f"Bearer {jwt_value}", body=None)
        if (type(app.get("id")) is not int or app["id"] != target.app_id
                or app.get("node_id") != target.app_node_id or app.get("slug") != target.app_slug):
            raise GitHubError("operator_comment_app_mismatch")
        installation = self._send_json(
            "GET", f"/app/installations/{target.installation_id}",
            authorization=f"Bearer {jwt_value}", body=None,
        )
        if (type(installation.get("id")) is not int
                or installation["id"] != target.installation_id
                or type(installation.get("app_id")) is not int
                or installation.get("app_id") != target.app_id
                or installation.get("app_slug") != target.app_slug
                or "suspended_at" not in installation or installation["suspended_at"] is not None):
            raise GitHubError("operator_comment_installation_mismatch")
        self.cleanup_state = "uncertain"  # A lost mint response can leave a live token.
        envelope = self._send_json(
            "POST", f"/app/installations/{target.installation_id}/access_tokens",
            authorization=f"Bearer {jwt_value}", body={
                "repository_ids": [target.repository_id],
                "permissions": dict(OPERATOR_COMMENT_PERMISSIONS),
            },
        )
        # Retain the token before validating the envelope so close_publisher()
        # also revokes an overprivileged or wrongly scoped issued credential.
        if _valid_bearer(envelope.get("token")):
            self._operator_token = str(envelope["token"])
            self.cleanup_state = "pending"
        self._operator_credential = self._verify_installation_token_response(envelope, now)
        if (self._operator_token is None
                or self._operator_credential.repository_node_id != target.repository_node_id):
            raise GitHubError("operator_comment_repository_mismatch")
        bot = self._operator_get("/users/" + quote(target.bot_login, safe=""))
        self._require_bot(bot)
        repository = self._operator_get(target.prefix)
        if (type(repository.get("id")) is not int or repository["id"] != target.repository_id
                or repository.get("node_id") != target.repository_node_id
                or repository.get("full_name") != f"{target.owner}/{target.repository}"):
            raise GitHubError("operator_comment_repository_mismatch")
        self._operator_ready = True

    def _installation_token(self) -> str:
        # Never refresh: cleanup owns exactly the one credential minted above.
        if (self._operator_token is None or self._operator_credential is None
                or self._operator_credential.expires_at <= self._clock()):
            raise GitHubError("operator_comment_token_unavailable")
        return self._operator_token

    def _installation_credentials(self) -> _CachedToken:
        # Inherited operations must not mint a second, untracked credential.
        raise GitHubError("operator_comment_token_unavailable")

    def _operator_get(self, path: str) -> Mapping[str, Any]:
        target = self.target
        allowed = {
            target.prefix,
            "/users/" + quote(target.bot_login, safe=""),
            f"{target.prefix}/pulls/{target.pr_number}",
            f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}",
        }
        comment = re.fullmatch(re.escape(target.prefix) + r"/issues/comments/[1-9][0-9]{0,19}", path)
        if path not in allowed and comment is None:
            raise GitHubError("github_request_not_allowed")
        return self._send_json("GET", path, authorization=f"Bearer {self._installation_token()}",
                               body=None)

    def _require_bot(self, value: Mapping[str, Any]) -> None:
        target = self.target
        if (type(value.get("id")) is not int or value["id"] != target.bot_id
                or value.get("node_id") != target.bot_node_id
                or value.get("login") != target.bot_login or value.get("type") != "Bot"):
            raise GitHubError("operator_comment_bot_mismatch")

    def require_target(self, *, fresh: bool) -> bool:
        if not self._operator_ready:
            raise GitHubError("operator_comment_publisher_unverified")
        target = self.target
        pr = self._operator_get(f"{target.prefix}/pulls/{target.pr_number}")
        base, head = pr.get("base"), pr.get("head")
        if not isinstance(base, Mapping) or not isinstance(head, Mapping):
            raise GitHubError("operator_comment_target_malformed")
        repository = base.get("repo")
        if (type(pr.get("number")) is not int or pr["number"] != target.pr_number
                or pr.get("node_id") != target.pr_node_id
                or not isinstance(repository, Mapping)
                or type(repository.get("id")) is not int
                or repository.get("id") != target.repository_id
                or repository.get("node_id") != target.repository_node_id):
            raise GitHubError("operator_comment_target_mismatch")
        ref = self._operator_get(f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}")
        obj = ref.get("object")
        if (ref.get("ref") != f"refs/heads/{target.base_ref}" or not isinstance(obj, Mapping)
                or obj.get("type") != "commit"
                or not isinstance(obj.get("sha"), str)
                or not re.fullmatch(r"[0-9a-f]{40}", obj["sha"])):
            raise GitHubError("operator_comment_base_malformed")
        head_repo = head.get("repo")
        current = (pr.get("state") == "open" and pr.get("merged") is False
                   and base.get("ref") == target.base_ref and head.get("ref") == target.head_ref
                   and head.get("sha") == target.head_sha and obj["sha"] == target.base_sha
                   and isinstance(head_repo, Mapping) and type(head_repo.get("id")) is int
                   and head_repo.get("id") == target.repository_id
                   and head_repo.get("node_id") == target.repository_node_id)
        if fresh and not current:
            raise GitHubError("operator_comment_target_moved")
        return bool(current)

    def _artifact(self, value: Mapping[str, Any]) -> dict[str, Any]:
        target = self.target
        identifier = value.get("id")
        if type(identifier) is not int or not 0 < identifier < 10**20:
            raise GitHubError("operator_comment_readback_mismatch")
        # Keep a validated POST identifier even when a later readback is
        # malformed or names another comment. It is the reconciliation anchor.
        if self.observed_comment_id is None:
            self.observed_comment_id = identifier
        app, bot = value.get("performed_via_github_app"), value.get("user")
        api = "https://api.github.com" + target.prefix
        html = f"https://github.com/{target.owner}/{target.repository}/pull/{target.pr_number}"
        if (not isinstance(value.get("node_id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", value["node_id"])
                or value.get("url") != f"{api}/issues/comments/{identifier}"
                or value.get("html_url") != f"{html}#issuecomment-{identifier}"
                or value.get("issue_url") != f"{api}/issues/{target.pr_number}"
                or value.get("body") != self.body or not isinstance(bot, Mapping)
                or not isinstance(app, Mapping) or type(app.get("id")) is not int
                or app.get("id") != target.app_id
                or app.get("node_id") != target.app_node_id or app.get("slug") != target.app_slug):
            raise GitHubError("operator_comment_readback_mismatch")
        self._require_bot(bot)
        return {"id": identifier, "node_id": value["node_id"], "url": value["html_url"]}

    def publish(self) -> dict[str, Any]:
        if self.post_attempted:
            raise GitHubError("operator_comment_post_already_attempted")
        self.require_target(fresh=True)
        self.post_attempted = True  # A lost/malformed response remains uncertain.
        value = self._send_json(
            "POST", f"{self.target.prefix}/issues/{self.target.pr_number}/comments",
            authorization=f"Bearer {self._installation_token()}", body={"body": self.body},
        )
        posted = self._artifact(value)
        observed = self.observe(posted["id"])
        if observed["id"] != posted["id"] or observed["node_id"] != posted["node_id"]:
            raise GitHubError("operator_comment_readback_mismatch")
        return observed

    def observe(self, identifier: int) -> dict[str, Any]:
        if type(identifier) is not int or not 0 < identifier < 10**20:
            raise GitHubError("operator_comment_invalid_comment_id")
        current = self.require_target(fresh=False)
        value = self._operator_get(f"{self.target.prefix}/issues/comments/{identifier}")
        result = self._artifact(value)
        if result["id"] != identifier:
            raise GitHubError("operator_comment_readback_mismatch")
        self._observed_artifact = deepcopy(dict(value))
        return {**result, "tuple_current": current}

    def close_publisher(self) -> None:
        token, self._operator_token = self._operator_token, None
        self._operator_ready = False
        try:
            if token is not None:
                revoke_claim_authority_token(token, sender=self._sender, timeout=self._timeout)
                self.cleanup_state = "completed"
        except GitHubError as error:
            self.cleanup_state = ("failed" if error.code in {
                "github_authentication_failed", "github_permission_denied",
                "not_found", "github_invalid_request",
            } else "uncertain")
            raise
        except Exception:
            self.cleanup_state = "uncertain"
            raise
        finally:
            self.close()


@dataclass(frozen=True)
class OperatorPRTarget:
    """Exact operator expectations; this data does not authenticate approval."""

    owner: str
    repository: str
    repository_id: int
    repository_node_id: str
    head_ref: str
    head_sha: str
    base_ref: str
    base_sha: str
    app_id: int
    app_node_id: str
    app_slug: str
    installation_id: int
    bot_id: int
    bot_node_id: str
    title: str
    draft: bool

    def __post_init__(self) -> None:
        for name in ("repository_id", "app_id", "installation_id", "bot_id"):
            value = getattr(self, name)
            if type(value) is not int or not 0 < value < 10**10:
                raise ValueError("invalid operator PR identifier")
        for name in ("repository_node_id", "app_node_id", "bot_node_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", value):
                raise ValueError("invalid operator PR node identifier")
        for name in ("owner", "repository"):
            value = getattr(self, name)
            if (not isinstance(value, str) or value in {".", ".."}
                    or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value)):
                raise ValueError("invalid operator PR repository")
        for name in ("head_sha", "base_sha"):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
                raise ValueError("invalid operator PR SHA")
        # This is deliberately stricter than the legacy coordination-author
        # grammar. Local Git independently checks both complete refs as well.
        if (not isinstance(self.head_ref, str)
                or re.fullmatch(r"agent/[a-z][a-z0-9]{0,15}/(?:claude|codex|mistral)/"
                                r"[a-z0-9]+(?:-[a-z0-9]+)+", self.head_ref) is None
                or len(self.head_ref.rsplit("/", 1)[-1]) > 100):
            raise ValueError("invalid operator PR agent branch")
        for value in (self.head_ref, self.base_ref):
            if (not isinstance(value, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}", value)
                    or any(part in value for part in ("..", "//"))
                    or any(part.startswith(".") or part.endswith(".lock") for part in value.split("/"))
                    or value.endswith(("/", "."))):
                raise ValueError("unsupported operator PR ref")
        if self.head_ref == self.base_ref:
            raise ValueError("operator PR head and base must differ")
        if (not isinstance(self.app_slug, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", self.app_slug)):
            raise ValueError("invalid operator PR App slug")
        if (not isinstance(self.title, str) or not _TITLE_PATTERN.fullmatch(self.title)
                or not self.title.strip() or type(self.draft) is not bool):
            raise ValueError("invalid operator PR title or draft")
        self.title.encode("utf-8", "strict")

    @property
    def prefix(self) -> str:
        return f"/repos/{self.owner}/{self.repository}"

    @property
    def bot_login(self) -> str:
        return self.app_slug + "[bot]"


class OperatorPRTransport(GitHubAppTransport):
    """One mint, one PR POST, no refresh or generic mutation.

    Publication is not_attempted/uncertain/confirmed/observed. Tuple freshness
    is unverified/current/stale. Cleanup is not_needed/uncertain/pending/
    completed/failed. These observations are intentionally independent.
    """

    def __init__(self, target: OperatorPRTarget, body: str, *, private_key_pem: bytes,
                 sender: HTTPSender | None = None, jwt_encoder: JWTEncoder | None = None,
                 clock: Clock = time.time) -> None:
        if (not isinstance(target, OperatorPRTarget) or not isinstance(body, str)
                or not body.strip() or "\x00" in body or len(body.encode("utf-8")) > 48_000):
            raise ValueError("invalid operator PR payload")
        super().__init__(
            owner=target.owner, repository=target.repository, repository_id=target.repository_id,
            protected_branch=target.base_ref, app_id=target.app_id,
            installation_id=target.installation_id, private_key_pem=private_key_pem,
            sender=sender if sender is not None else BoundedGitHubSender(inherit_network_environment=False),
            jwt_encoder=jwt_encoder, clock=clock, access_profile="operator-pr", timeout=5,
        )
        self.target, self.body = target, body
        self.post_attempted = False
        self.publication_state = "not_attempted"
        self.tuple_state = "unverified"
        self.cleanup_state = "not_needed"
        self.observed_pr: dict[str, Any] | None = None
        self._pr_token: str | None = None
        self._pr_credential: _CachedToken | None = None
        self._pr_started = False
        self._pr_ready = False
        self._pr_number: int | None = None

    def open_publisher(self) -> None:
        if self._pr_started:
            raise GitHubError("operator_pr_already_started")
        self._pr_started = True
        target, now = self.target, self._clock()
        jwt_value = self._jwt_encoder(
            {"iat": int(now) - _JWT_CLOCK_SKEW_SECONDS,
             "exp": int(now) + _JWT_FUTURE_LIFETIME_SECONDS, "iss": str(target.app_id)},
            self._private_key_pem, "RS256",
        )
        if isinstance(jwt_value, bytes):
            jwt_value = jwt_value.decode("ascii")
        if not _valid_bearer(jwt_value):
            raise GitHubError("invalid_app_jwt")
        app = self._send_json("GET", "/app", authorization=f"Bearer {jwt_value}", body=None)
        if (type(app.get("id")) is not int or app["id"] != target.app_id
                or app.get("node_id") != target.app_node_id or app.get("slug") != target.app_slug):
            raise GitHubError("operator_pr_app_mismatch")
        installation = self._send_json(
            "GET", f"/app/installations/{target.installation_id}",
            authorization=f"Bearer {jwt_value}", body=None,
        )
        if (type(installation.get("id")) is not int or installation["id"] != target.installation_id
                or type(installation.get("app_id")) is not int
                or installation["app_id"] != target.app_id
                or installation.get("app_slug") != target.app_slug
                or "suspended_at" not in installation or installation["suspended_at"] is not None):
            raise GitHubError("operator_pr_installation_mismatch")
        self.cleanup_state = "uncertain"  # A lost mint response can leave a live token.
        envelope = self._send_json(
            "POST", f"/app/installations/{target.installation_id}/access_tokens",
            authorization=f"Bearer {jwt_value}", body={
                "repository_ids": [target.repository_id], "permissions": dict(OPERATOR_PR_PERMISSIONS),
            },
        )
        if _valid_bearer(envelope.get("token")):
            self._pr_token = str(envelope["token"])
            self.cleanup_state = "pending"
        self._pr_credential = self._verify_installation_token_response(envelope, now)
        repositories = envelope.get("repositories")
        if (self._pr_token is None or not isinstance(repositories, list) or len(repositories) != 1
                or type(repositories[0].get("id")) is not int
                or self._pr_credential.repository_node_id != target.repository_node_id
                or envelope.get("repository_selection") != "selected"):
            raise GitHubError("operator_pr_repository_mismatch")
        self._require_bot(self._pr_get("/users/" + quote(target.bot_login, safe="")))
        self._require_repository(self._pr_get(target.prefix), default=True)
        self._pr_ready = True

    def _installation_token(self) -> str:
        if (self._pr_token is None or self._pr_credential is None
                or self._pr_credential.expires_at <= self._clock()):
            raise GitHubError("operator_pr_token_unavailable")
        return self._pr_token

    def _installation_credentials(self) -> _CachedToken:
        raise GitHubError("operator_pr_token_unavailable")

    def _exchange_installation_token(self, now: float) -> _CachedToken:
        raise GitHubError("operator_pr_token_unavailable")

    def _pr_get(self, path: str) -> Mapping[str, Any]:
        target = self.target
        allowed = {target.prefix, "/users/" + quote(target.bot_login, safe=""),
                   f"{target.prefix}/git/ref/heads/{quote(target.head_ref, safe='')}",
                   f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}"}
        if self._pr_number is not None:
            allowed.add(f"{target.prefix}/pulls/{self._pr_number}")
        if path not in allowed:
            raise GitHubError("github_request_not_allowed")
        return self._send_json("GET", path, authorization=f"Bearer {self._installation_token()}", body=None)

    def _require_bot(self, value: Any) -> None:
        target = self.target
        if (not isinstance(value, Mapping) or type(value.get("id")) is not int
                or value["id"] != target.bot_id or value.get("node_id") != target.bot_node_id
                or value.get("login") != target.bot_login or value.get("type") != "Bot"):
            raise GitHubError("operator_pr_bot_mismatch")

    def _require_repository(self, value: Any, *, default: bool = False) -> None:
        target = self.target
        if (not isinstance(value, Mapping) or type(value.get("id")) is not int
                or value["id"] != target.repository_id or value.get("node_id") != target.repository_node_id
                or value.get("full_name") != f"{target.owner}/{target.repository}"
                or (default and value.get("default_branch") != target.base_ref)):
            raise GitHubError("operator_pr_repository_mismatch")

    def _live_tuple(self) -> bool:
        if not self._pr_ready:
            raise GitHubError("operator_pr_publisher_unverified")
        self.tuple_state = "unverified"
        self._require_repository(self._pr_get(self.target.prefix), default=True)
        current = True
        for name, expected in ((self.target.head_ref, self.target.head_sha),
                               (self.target.base_ref, self.target.base_sha)):
            ref = self._pr_get(f"{self.target.prefix}/git/ref/heads/{quote(name, safe='')}")
            obj = ref.get("object")
            if (ref.get("ref") != "refs/heads/" + name or not isinstance(obj, Mapping)
                    or obj.get("type") != "commit" or not isinstance(obj.get("sha"), str)
                    or re.fullmatch(r"[0-9a-f]{40}", obj["sha"]) is None):
                raise GitHubError("operator_pr_ref_malformed")
            current = current and obj["sha"] == expected
        self.tuple_state = "current" if current else "stale"
        return current

    def _artifact(self, value: Mapping[str, Any]) -> dict[str, Any]:
        target = self.target
        head, base = value.get("head"), value.get("base")
        if not isinstance(head, Mapping) or not isinstance(base, Mapping):
            raise GitHubError("operator_pr_readback_mismatch")
        self._require_repository(head.get("repo"))
        self._require_repository(base.get("repo"))
        self._require_bot(value.get("user"))
        number, identifier, node = value.get("number"), value.get("id"), value.get("node_id")
        if (type(number) is not int or not 0 < number < 10**10
                or type(identifier) is not int or not 0 < identifier < 10**20
                or not isinstance(node, str) or re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", node) is None
                or value.get("url") != f"{GITHUB_API_ORIGIN}{target.prefix}/pulls/{number}"
                or value.get("html_url") != f"https://github.com/{target.owner}/{target.repository}/pull/{number}"
                or (self._pr_number is not None and number != self._pr_number)):
            raise GitHubError("operator_pr_readback_mismatch")
        artifact = {"number": number, "id": identifier, "node_id": node, "url": value["html_url"]}
        if self.observed_pr is None:
            self.observed_pr = artifact
        elif self.observed_pr != artifact:
            raise GitHubError("operator_pr_readback_mismatch")
        if (value.get("title") != target.title or value.get("body") != self.body
                or type(value.get("draft")) is not bool or value["draft"] != target.draft
                or head.get("ref") != target.head_ref or base.get("ref") != target.base_ref
                or value.get("state") not in {"open", "closed"} or type(value.get("merged")) is not bool):
            raise GitHubError("operator_pr_readback_mismatch")
        if head.get("sha") != target.head_sha:
            self.tuple_state = "stale"
            raise GitHubError("operator_pr_creation_head_mismatch")
        return artifact

    def create(self, *, before_publish: Callable[[], None]) -> dict[str, Any]:
        if self.post_attempted or self._pr_number is not None:
            raise GitHubError("operator_pr_post_already_attempted")
        if not self._live_tuple():
            raise GitHubError("operator_pr_target_moved")
        before_publish()
        # No request can use an expired credential and no automatic refresh is
        # available. Mark before sending: a lost response is never replayed.
        token = self._installation_token()
        self.post_attempted = True
        self.publication_state = "uncertain"
        self.tuple_state = "unverified"
        value = self._send_json("POST", f"{self.target.prefix}/pulls", authorization=f"Bearer {token}", body={
            "head": self.target.head_ref, "base": self.target.base_ref,
            "title": self.target.title, "body": self.body, "draft": self.target.draft,
            "maintainer_can_modify": False,
        })
        posted = self._artifact(value)
        self._pr_number = posted["number"]
        readback = self._pr_get(f"{self.target.prefix}/pulls/{self._pr_number}")
        observed = self._artifact(readback)
        self.publication_state = "confirmed"
        current = self._live_tuple()
        if not current or any(pr["state"] != "open" or pr["merged"] for pr in (value, readback)):
            self.tuple_state = "stale"
            raise GitHubError("operator_pr_target_moved")
        return observed

    def observe(self, pr_number: int) -> dict[str, Any]:
        if (not self._pr_ready or type(pr_number) is not int or not 0 < pr_number < 10**10
                or self.post_attempted or self._pr_number is not None):
            raise GitHubError("operator_pr_observation_not_allowed")
        self._pr_number = pr_number
        self.publication_state = "uncertain"
        value = self._pr_get(f"{self.target.prefix}/pulls/{pr_number}")
        observed = self._artifact(value)
        self.publication_state = "observed"
        current = self._live_tuple()
        if not current or value["state"] != "open" or value["merged"]:
            self.tuple_state = "stale"
            raise GitHubError("operator_pr_target_moved")
        return observed

    def close_publisher(self) -> None:
        token, self._pr_token = self._pr_token, None
        self._pr_ready = False
        try:
            if token is not None:
                revoke_claim_authority_token(token, sender=self._sender, timeout=self._timeout)
                self.cleanup_state = "completed"
        except GitHubError as error:
            self.cleanup_state = ("failed" if error.code in {
                "github_authentication_failed", "github_permission_denied", "not_found", "github_invalid_request",
            } else "uncertain")
            raise
        except Exception:
            self.cleanup_state = "uncertain"
            raise
        finally:
            self.close()


@dataclass(frozen=True)
class PullRetargetTarget(OperatorCommentTarget):
    """Exact old PR tuple and the intended protected destination branch."""

    new_base_ref: str
    new_base_sha: str

    def __post_init__(self) -> None:
        OperatorCommentTarget.__post_init__(self)
        values = {field.name: getattr(self, field.name) for field in fields(OperatorCommentTarget)}
        values.update(base_ref=self.new_base_ref, base_sha=self.new_base_sha)
        OperatorCommentTarget(**values)
        if self.base_ref == self.new_base_ref or self.head_ref == self.new_base_ref:
            raise ValueError("retarget requires a distinct destination branch")


class PullRetargetTransport(GitHubAppTransport):
    """One authenticated base-only PATCH with independent effect readback.

    This is a sibling of the comment and merge transports: their mutation
    contracts remain unchanged. The token cannot write git contents, checks
    or reviews through this interface. Generic requests are denied.

    GitHub's PATCH endpoint has no head/base compare-and-swap. The before and
    after readings detect movement; they cannot prevent the intervening race
    or attribute a concurrent matching change to this invocation. Once PATCH
    is attempted, any unverified result is uncertain and must not be replayed.
    """

    def __init__(self, target: PullRetargetTarget, *, private_key_pem: bytes,
                 sender: HTTPSender | None = None, jwt_encoder: JWTEncoder | None = None,
                 clock: Clock = time.time) -> None:
        if not isinstance(target, PullRetargetTarget):
            raise ValueError("invalid pull retarget target")
        super().__init__(
            owner=target.owner, repository=target.repository,
            repository_id=target.repository_id, protected_branch=target.new_base_ref,
            app_id=target.app_id, installation_id=target.installation_id,
            private_key_pem=private_key_pem, sender=sender, jwt_encoder=jwt_encoder,
            clock=clock, access_profile="pull-retarget", timeout=10,
        )
        self.target = target
        self.patch_attempted = False
        self.observed_base_ref: str | None = None
        self._retarget_token: str | None = None
        self._retarget_credential: _CachedToken | None = None
        self._retarget_started = False
        self._retarget_ready = False
        self.cleanup_state = "not_needed"

    def open_publisher(self) -> None:
        if self._retarget_started:
            raise GitHubError("pull_retarget_already_started")
        self._retarget_started = True
        target = self.target
        now = self._clock()
        jwt_value = self._jwt_encoder(
            {"iat": int(now) - _JWT_CLOCK_SKEW_SECONDS,
             "exp": int(now) + _JWT_FUTURE_LIFETIME_SECONDS, "iss": str(target.app_id)},
            self._private_key_pem, "RS256",
        )
        if isinstance(jwt_value, bytes):
            jwt_value = jwt_value.decode("ascii")
        if not _valid_bearer(jwt_value):
            raise GitHubError("invalid_app_jwt")
        app = self._send_json("GET", "/app", authorization=f"Bearer {jwt_value}", body=None)
        if (type(app.get("id")) is not int or app["id"] != target.app_id
                or app.get("node_id") != target.app_node_id or app.get("slug") != target.app_slug):
            raise GitHubError("pull_retarget_app_mismatch")
        installation = self._send_json(
            "GET", f"/app/installations/{target.installation_id}",
            authorization=f"Bearer {jwt_value}", body=None,
        )
        if (type(installation.get("id")) is not int
                or installation["id"] != target.installation_id
                or type(installation.get("app_id")) is not int
                or installation.get("app_id") != target.app_id
                or installation.get("app_slug") != target.app_slug
                or "suspended_at" not in installation or installation["suspended_at"] is not None):
            raise GitHubError("pull_retarget_installation_mismatch")
        self.cleanup_state = "uncertain"  # A lost mint response can leave a live token.
        envelope = self._send_json(
            "POST", f"/app/installations/{target.installation_id}/access_tokens",
            authorization=f"Bearer {jwt_value}", body={
                "repository_ids": [target.repository_id],
                "permissions": dict(PULL_RETARGET_PERMISSIONS),
            },
        )
        # Retain the token before validating the envelope so close_publisher()
        # also revokes an overprivileged or wrongly scoped issued credential.
        if _valid_bearer(envelope.get("token")):
            self._retarget_token = str(envelope["token"])
            self.cleanup_state = "pending"
        self._retarget_credential = self._verify_installation_token_response(envelope, now)
        if (self._retarget_token is None
                or self._retarget_credential.repository_node_id != target.repository_node_id):
            raise GitHubError("pull_retarget_repository_mismatch")
        bot = self._retarget_get("/users/" + quote(target.bot_login, safe=""))
        self._require_bot(bot)
        repository = self._retarget_get(target.prefix)
        if (type(repository.get("id")) is not int or repository["id"] != target.repository_id
                or repository.get("node_id") != target.repository_node_id
                or repository.get("full_name") != f"{target.owner}/{target.repository}"):
            raise GitHubError("pull_retarget_repository_mismatch")
        self._retarget_ready = True


    def _installation_token(self) -> str:
        # Never refresh: cleanup owns exactly the one credential minted above.
        if (self._retarget_token is None or self._retarget_credential is None
                or self._retarget_credential.expires_at <= self._clock()):
            raise GitHubError("pull_retarget_token_unavailable")
        return self._retarget_token


    def _installation_credentials(self) -> _CachedToken:
        # Inherited operations must not mint a second, untracked credential.
        raise GitHubError("pull_retarget_token_unavailable")


    def _require_bot(self, value: Mapping[str, Any]) -> None:
        target = self.target
        if (type(value.get("id")) is not int or value["id"] != target.bot_id
                or value.get("node_id") != target.bot_node_id
                or value.get("login") != target.bot_login or value.get("type") != "Bot"):
            raise GitHubError("pull_retarget_bot_mismatch")


    def _retarget_get(self, path: str) -> Mapping[str, Any]:
        target = self.target
        allowed = {
            target.prefix,
            "/users/" + quote(target.bot_login, safe=""),
            f"{target.prefix}/pulls/{target.pr_number}",
            f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}",
            f"{target.prefix}/git/ref/heads/{quote(target.new_base_ref, safe='')}",
            f"{target.prefix}/branches/{quote(target.new_base_ref, safe='')}",
        }
        if path not in allowed:
            raise GitHubError("github_request_not_allowed")
        return self._send_json("GET", path, authorization=f"Bearer {self._installation_token()}",
                               body=None)

    def _require_ref(self, name: str, sha: str) -> None:
        value = self._retarget_get(
            f"{self.target.prefix}/git/ref/heads/{quote(name, safe='')}"
        )
        obj = value.get("object")
        if (value.get("ref") != f"refs/heads/{name}" or not isinstance(obj, Mapping)
                or obj.get("type") != "commit" or obj.get("sha") != sha):
            raise GitHubError("pull_retarget_base_moved")

    def _require_destination(self) -> None:
        target = self.target
        self._require_ref(target.new_base_ref, target.new_base_sha)
        branch = self._retarget_get(
            f"{target.prefix}/branches/{quote(target.new_base_ref, safe='')}"
        )
        commit = branch.get("commit")
        if (branch.get("name") != target.new_base_ref or branch.get("protected") is not True
                or not isinstance(commit, Mapping) or commit.get("sha") != target.new_base_sha):
            raise GitHubError("pull_retarget_destination_unverified")

    def _require_pull(self, pull: Mapping[str, Any], *, after: bool) -> None:
        target = self.target
        base, head = pull.get("base"), pull.get("head")
        if not isinstance(base, Mapping) or not isinstance(head, Mapping):
            raise GitHubError("pull_retarget_target_malformed")
        expected_base = target.new_base_ref if after else target.base_ref
        if (type(pull.get("number")) is not int or pull["number"] != target.pr_number
                or pull.get("node_id") != target.pr_node_id
                or pull.get("state") != "open" or pull.get("merged") is not False
                or base.get("ref") != expected_base or head.get("ref") != target.head_ref
                or head.get("sha") != target.head_sha):
            raise GitHubError("pull_retarget_target_moved")
        for side in (head, base):
            repo = side.get("repo")
            if (not isinstance(repo, Mapping) or type(repo.get("id")) is not int
                    or repo["id"] != target.repository_id
                    or repo.get("node_id") != target.repository_node_id):
                raise GitHubError("pull_retarget_repository_mismatch")

    def require_target(self, *, after: bool) -> None:
        if not self._retarget_ready:
            raise GitHubError("pull_retarget_publisher_unverified")
        target = self.target
        pull = self._retarget_get(f"{target.prefix}/pulls/{target.pr_number}")
        self._require_pull(pull, after=after)
        if not after:
            self._require_ref(target.base_ref, target.base_sha)
        self._require_destination()

    def retarget(self) -> dict[str, Any]:
        if self.patch_attempted:
            raise GitHubError("pull_retarget_patch_already_attempted")
        self.require_target(after=False)
        self.patch_attempted = True
        target = self.target
        value = self._send_json(
            "PATCH", f"{target.prefix}/pulls/{target.pr_number}",
            authorization=f"Bearer {self._installation_token()}",
            body={"base": target.new_base_ref},
        )
        base = value.get("base")
        if isinstance(base, Mapping) and base.get("ref") == target.new_base_ref:
            self.observed_base_ref = target.new_base_ref
        self._require_pull(value, after=True)
        self.require_target(after=True)
        return {
            "pr_number": target.pr_number, "head_sha": target.head_sha,
            "old_base_ref": target.base_ref, "old_base_sha": target.base_sha,
            "new_base_ref": target.new_base_ref, "new_base_sha": target.new_base_sha,
            "effect_observed": True,
        }

    def close_publisher(self) -> None:
        token, self._retarget_token = self._retarget_token, None
        self._retarget_ready = False
        try:
            if token is not None:
                revoke_claim_authority_token(token, sender=self._sender, timeout=self._timeout)
                self.cleanup_state = "completed"
        except GitHubError as error:
            self.cleanup_state = ("failed" if error.code in {
                "github_authentication_failed", "github_permission_denied",
                "not_found", "github_invalid_request",
            } else "uncertain")
            raise
        except Exception:
            self.cleanup_state = "uncertain"
            raise
        finally:
            self.close()



@dataclass(frozen=True)
class PullRecheckTarget(OperatorCommentTarget):
    """One current same-repository PR tuple; the label is not configurable."""


class PullRecheckTransport(GitHubAppTransport):
    """One ci:recheck add/remove cycle, never a head push or workflow dispatch.

    Caller persists an attempt before opening and always closes in finally.
    Existing labels, lost responses and changed tuples require reconciliation,
    never a blind retry or rollback. GitHub labels have no tuple CAS: before/
    after reads detect races but cannot prevent them or prove who caused an
    equivalent concurrent effect. A confirmed label cycle does not prove CI ran.
    """

    LABEL = "ci:recheck"

    def __init__(self, target: PullRecheckTarget, *, private_key_pem: bytes,
                 sender: HTTPSender | None = None, jwt_encoder: JWTEncoder | None = None,
                 clock: Clock = time.time) -> None:
        if not isinstance(target, PullRecheckTarget):
            raise ValueError("invalid pull recheck target")
        super().__init__(
            owner=target.owner, repository=target.repository,
            repository_id=target.repository_id, protected_branch=target.base_ref,
            app_id=target.app_id, installation_id=target.installation_id,
            private_key_pem=private_key_pem, sender=sender, jwt_encoder=jwt_encoder,
            clock=clock, access_profile="pull-recheck", timeout=10,
        )
        self.target = target
        self.post_attempted = self.remove_attempted = self._cycle_started = False
        self.label_state = "unobserved"
        self._recheck_token: str | None = None
        self._recheck_credential: _CachedToken | None = None
        self._recheck_started = self._recheck_ready = False
        self.cleanup_state = "not_needed"

    def open_publisher(self) -> None:
        if self._recheck_started:
            raise GitHubError("pull_recheck_already_started")
        self._recheck_started = True
        target = self.target
        now = self._clock()
        jwt_value = self._jwt_encoder(
            {"iat": int(now) - _JWT_CLOCK_SKEW_SECONDS,
             "exp": int(now) + _JWT_FUTURE_LIFETIME_SECONDS, "iss": str(target.app_id)},
            self._private_key_pem, "RS256",
        )
        if isinstance(jwt_value, bytes):
            jwt_value = jwt_value.decode("ascii")
        if not _valid_bearer(jwt_value):
            raise GitHubError("invalid_app_jwt")
        app = self._send_json("GET", "/app", authorization=f"Bearer {jwt_value}", body=None)
        if (type(app.get("id")) is not int or app["id"] != target.app_id
                or app.get("node_id") != target.app_node_id or app.get("slug") != target.app_slug):
            raise GitHubError("pull_recheck_app_mismatch")
        installation = self._send_json(
            "GET", f"/app/installations/{target.installation_id}",
            authorization=f"Bearer {jwt_value}", body=None,
        )
        if (type(installation.get("id")) is not int
                or installation["id"] != target.installation_id
                or type(installation.get("app_id")) is not int
                or installation.get("app_id") != target.app_id
                or installation.get("app_slug") != target.app_slug
                or "suspended_at" not in installation or installation["suspended_at"] is not None):
            raise GitHubError("pull_recheck_installation_mismatch")
        self.cleanup_state = "uncertain"  # A lost mint response can leave a live token.
        envelope = self._send_json(
            "POST", f"/app/installations/{target.installation_id}/access_tokens",
            authorization=f"Bearer {jwt_value}", body={
                "repository_ids": [target.repository_id],
                "permissions": dict(PULL_RECHECK_PERMISSIONS),
            },
        )
        # Retain the token before validating the envelope so close_publisher()
        # also revokes an overprivileged or wrongly scoped issued credential.
        if _valid_bearer(envelope.get("token")):
            self._recheck_token = str(envelope["token"])
            self.cleanup_state = "pending"
        self._recheck_credential = self._verify_installation_token_response(envelope, now)
        if (self._recheck_token is None
                or self._recheck_credential.repository_node_id != target.repository_node_id):
            raise GitHubError("pull_recheck_repository_mismatch")
        bot = self._recheck_get("/users/" + quote(target.bot_login, safe=""))
        self._require_bot(bot)
        self._require_repository()
        self._recheck_ready = True


    def _installation_token(self) -> str:
        # Never refresh: cleanup owns exactly the one credential minted above.
        if (self._recheck_token is None or self._recheck_credential is None
                or self._recheck_credential.expires_at <= self._clock()):
            raise GitHubError("pull_recheck_token_unavailable")
        return self._recheck_token


    def _installation_credentials(self) -> _CachedToken:
        # Inherited operations must not mint a second, untracked credential.
        raise GitHubError("pull_recheck_token_unavailable")


    def _require_bot(self, value: Mapping[str, Any]) -> None:
        target = self.target
        if (type(value.get("id")) is not int or value["id"] != target.bot_id
                or value.get("node_id") != target.bot_node_id
                or value.get("login") != target.bot_login or value.get("type") != "Bot"):
            raise GitHubError("pull_recheck_bot_mismatch")


    def _recheck_get(self, path: str) -> Mapping[str, Any]:
        target = self.target
        allowed = {
            target.prefix,
            "/users/" + quote(target.bot_login, safe=""),
            f"{target.prefix}/pulls/{target.pr_number}",
            f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}",
            f"{target.prefix}/branches/{quote(target.base_ref, safe='')}",
            f"{target.prefix}/labels/{quote(self.LABEL, safe='')}",
        }
        if path not in allowed:
            raise GitHubError("github_request_not_allowed")
        api_version = (GITHUB_RECHECK_READ_API_VERSION
                       if path == f"{target.prefix}/pulls/{target.pr_number}" else None)
        return self._send_json("GET", path, authorization=f"Bearer {self._installation_token()}",
                               body=None, api_version=api_version)

    def _require_repository(self) -> None:
        target = self.target
        repository = self._recheck_get(target.prefix)
        if (type(repository.get("id")) is not int or repository["id"] != target.repository_id
                or repository.get("node_id") != target.repository_node_id
                or repository.get("full_name") != f"{target.owner}/{target.repository}"
                or repository.get("default_branch") != target.base_ref):
            raise GitHubError("pull_recheck_repository_mismatch")

    def require_target(self) -> None:
        if not self._recheck_ready:
            raise GitHubError("pull_recheck_publisher_unverified")
        self._require_repository()
        target = self.target
        pull = self._recheck_get(f"{target.prefix}/pulls/{target.pr_number}")
        base, head = pull.get("base"), pull.get("head")
        if not isinstance(base, Mapping) or not isinstance(head, Mapping):
            raise GitHubError("pull_recheck_target_malformed")
        if (type(pull.get("number")) is not int or pull["number"] != target.pr_number
                or pull.get("node_id") != target.pr_node_id
                or pull.get("state") != "open" or pull.get("merged") is not False
                or base.get("ref") != target.base_ref or head.get("ref") != target.head_ref
                or head.get("sha") != target.head_sha):
            raise GitHubError("pull_recheck_target_moved")
        for side in (head, base):
            repo = side.get("repo")
            if (not isinstance(repo, Mapping) or type(repo.get("id")) is not int
                    or repo["id"] != target.repository_id
                    or repo.get("node_id") != target.repository_node_id):
                raise GitHubError("pull_recheck_repository_mismatch")
        ref = self._recheck_get(
            f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}"
        )
        obj = ref.get("object")
        if (ref.get("ref") != f"refs/heads/{target.base_ref}" or not isinstance(obj, Mapping)
                or obj.get("type") != "commit" or obj.get("sha") != target.base_sha):
            raise GitHubError("pull_recheck_base_moved")
        branch = self._recheck_get(f"{target.prefix}/branches/{quote(target.base_ref, safe='')}")
        commit = branch.get("commit")
        if (branch.get("name") != target.base_ref or branch.get("protected") is not True
                or not isinstance(commit, Mapping) or commit.get("sha") != target.base_sha):
            raise GitHubError("pull_recheck_base_unverified")
        # A labeled event can reuse GitHub's cached test merge after main moves.
        # The live ref above, not the PR's cached base.sha, binds the tested base.
        merge_sha = pull.get("merge_commit_sha")
        if not isinstance(merge_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", merge_sha):
            raise GitHubError("pull_recheck_test_merge_stale")
        tested = self._send_json(
            "GET", f"{target.prefix}/git/commits/{merge_sha}",
            authorization=f"Bearer {self._installation_token()}", body=None,
        )
        parents = tested.get("parents")
        if (tested.get("sha") != merge_sha or not isinstance(parents, list)
                or any(not isinstance(p, Mapping) for p in parents)
                or [p.get("sha") for p in parents] != [target.base_sha, target.head_sha]):
            raise GitHubError("pull_recheck_test_merge_stale")

    def _label_present(self, values: Any, label: Mapping[str, Any]) -> bool:
        # Refuse a full page rather than mistaking a truncated list for absence.
        if not isinstance(values, list) or len(values) >= 100:
            raise GitHubError("pull_recheck_labels_incomplete")
        seen = set()
        for value in values:
            if (not isinstance(value, Mapping) or not isinstance(value.get("name"), str)
                    or type(value.get("id")) is not int or value["id"] <= 0):
                raise GitHubError("pull_recheck_label_malformed")
            name = value["name"].casefold()
            if name in seen:
                raise GitHubError("pull_recheck_labels_duplicate")
            seen.add(name)
            if name == self.LABEL and any(value.get(k) != label[k] for k in ("name", "id", "node_id")):
                raise GitHubError("pull_recheck_label_changed")
        return self.LABEL in seen

    def _read_labels(self, label: Mapping[str, Any]) -> bool:
        value = self._send_json(
            "GET", f"{self.target.prefix}/issues/{self.target.pr_number}/labels?per_page=100",
            authorization=f"Bearer {self._installation_token()}", body=None, allow_array=True,
        )
        return self._label_present(value, label)

    def recheck(self) -> dict[str, Any]:
        if self._cycle_started:
            raise GitHubError("pull_recheck_already_attempted")
        self._cycle_started = True
        self.require_target()
        target = self.target
        label = self._recheck_get(f"{target.prefix}/labels/{quote(self.LABEL, safe='')}")
        if (label.get("name") != self.LABEL or type(label.get("id")) is not int
                or label["id"] <= 0 or not isinstance(label.get("node_id"), str)
                or not label["node_id"] or label.get("archived_at") is not None):
            raise GitHubError("pull_recheck_label_unverified")
        if self._read_labels(label):
            raise GitHubError("pull_recheck_label_already_present")
        self.require_target()
        path = f"{target.prefix}/issues/{target.pr_number}/labels"
        self.post_attempted = True
        self.label_state = "uncertain"
        value = self._send_json(
            "POST", path, authorization=f"Bearer {self._installation_token()}",
            body={"labels": [self.LABEL]}, allow_array=True,
        )
        if not self._label_present(value, label) or not self._read_labels(label):
            raise GitHubError("pull_recheck_add_unconfirmed")
        self.label_state = "present"
        self.require_target()
        self.remove_attempted = True
        self.label_state = "uncertain"
        value = self._send_json(
            "DELETE", path + "/" + quote(self.LABEL, safe=""),
            authorization=f"Bearer {self._installation_token()}", body=None, allow_array=True,
        )
        if self._label_present(value, label) or self._read_labels(label):
            raise GitHubError("pull_recheck_remove_unconfirmed")
        self.label_state = "absent"
        self.require_target()
        return {"pr_number": target.pr_number, "head_sha": target.head_sha,
                "base_ref": target.base_ref, "base_sha": target.base_sha,
                "label": self.LABEL, "label_cycle_observed": True, "ci_execution_verified": False}

    def close_publisher(self) -> None:
        token, self._recheck_token = self._recheck_token, None
        self._recheck_ready = False
        try:
            if token is not None:
                revoke_claim_authority_token(token, sender=self._sender, timeout=self._timeout)
                self.cleanup_state = "completed"
        except GitHubError as error:
            self.cleanup_state = ("failed" if error.code in {
                "github_authentication_failed", "github_permission_denied",
                "not_found", "github_invalid_request",
            } else "uncertain")
            raise
        except Exception:
            self.cleanup_state = "uncertain"
            raise
        finally:
            self.close()



@dataclass(frozen=True)
class PullBranchUpdateTarget(OperatorCommentTarget):
    """One same-repository agent/* PR tuple and the protected base it follows."""

    def __post_init__(self) -> None:
        OperatorCommentTarget.__post_init__(self)
        if not _AGENT_HEAD.fullmatch(self.head_ref) or self.head_ref == self.base_ref:
            raise ValueError("branch update requires an agent/* head ref")

    @property
    def bot_email(self) -> str:
        return bot_noreply_email(self.bot_id, self.bot_login)


def bot_noreply_email(bot_id: int, bot_login: str) -> str:
    """The author address GitHub records for a commit the App bot makes."""
    return f"{bot_id}+{bot_login}@users.noreply.github.com"


def branch_update_mismatch(parents: tuple[str, ...] | None, author_email: str | None, *,
                           head_sha: str, base_sha: str, bot_email: str) -> str | None:
    """Why a commit is not the App's update of ``head_sha`` with ``base_sha``.

    ``None`` means it is: exactly the head then the base as parents, authored
    by the bot. The transport applies this to GitHub's record of the new head,
    and ``doctor`` to a merge on a local agent branch.
    """
    if parents != (head_sha, base_sha):
        return "pull_branch_update_parents_unexpected"
    if author_email != bot_email:
        return "pull_branch_update_author_unexpected"
    return None


@dataclass(frozen=True)
class PullBranchUpdateResult:
    """Observed outcome of one update-branch invocation; never a token."""

    outcome: str  # "confirmed" | "refused" | "uncertain"
    new_head_sha: str | None
    parents: tuple[str, ...] | None
    reason: str | None
    author_email: str | None = None


class PullBranchUpdateTransport(GitHubAppTransport):
    """One App-authored update-branch PUT, pinned by ``expected_head_sha``.

    The resulting update commit is authored by the Coordinator bot, so it adds
    no vendor attribution to the PR. The token can write contents, but only
    the fixed GET reads and the single bound PUT reach the API. Generic
    requests, credential refresh and a second PUT are all denied.

    GitHub answers 202 and updates asynchronously. ``expected_head_sha`` is
    the only compare-and-swap the endpoint offers: it pins the head, not the
    base. The confirmation therefore reads the new head's parents and author
    and accepts only the bound head and base, in that order, and the bot.
    Once the PUT is attempted, any unverified result is uncertain.
    """

    def __init__(self, target: PullBranchUpdateTarget, *, private_key_pem: bytes,
                 sender: HTTPSender | None = None, jwt_encoder: JWTEncoder | None = None,
                 clock: Clock = time.time, poll_clock: Clock = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 poll_deadline_seconds: float = 90.0,
                 poll_interval_seconds: float = 3.0) -> None:
        if not isinstance(target, PullBranchUpdateTarget):
            raise ValueError("invalid pull branch update target")
        for value in (poll_deadline_seconds, poll_interval_seconds):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("invalid pull branch update polling bounds")
        if not 0 < poll_interval_seconds <= poll_deadline_seconds <= 600:
            raise ValueError("invalid pull branch update polling bounds")
        super().__init__(
            owner=target.owner, repository=target.repository,
            repository_id=target.repository_id, protected_branch=target.base_ref,
            app_id=target.app_id, installation_id=target.installation_id,
            private_key_pem=private_key_pem, sender=sender, jwt_encoder=jwt_encoder,
            clock=clock, access_profile="pull-branch-update", timeout=10,
        )
        self.target = target
        self.update_attempted = False
        self.observed_new_head: str | None = None
        self._poll_clock = poll_clock
        self._sleep = sleep
        self._poll_deadline = float(poll_deadline_seconds)
        self._poll_interval = float(poll_interval_seconds)
        self._update_token: str | None = None
        self._update_credential: _CachedToken | None = None
        self._update_started = self._update_ready = self._update_called = False
        self.cleanup_state = "not_needed"

    def open_publisher(self) -> None:
        if self._update_started:
            raise GitHubError("pull_branch_update_already_started")
        self._update_started = True
        target = self.target
        now = self._clock()
        jwt_value = self._jwt_encoder(
            {"iat": int(now) - _JWT_CLOCK_SKEW_SECONDS,
             "exp": int(now) + _JWT_FUTURE_LIFETIME_SECONDS, "iss": str(target.app_id)},
            self._private_key_pem, "RS256",
        )
        if isinstance(jwt_value, bytes):
            jwt_value = jwt_value.decode("ascii")
        if not _valid_bearer(jwt_value):
            raise GitHubError("invalid_app_jwt")
        app = self._send_json("GET", "/app", authorization=f"Bearer {jwt_value}", body=None)
        if (type(app.get("id")) is not int or app["id"] != target.app_id
                or app.get("node_id") != target.app_node_id or app.get("slug") != target.app_slug):
            raise GitHubError("pull_branch_update_app_mismatch")
        installation = self._send_json(
            "GET", f"/app/installations/{target.installation_id}",
            authorization=f"Bearer {jwt_value}", body=None,
        )
        if (type(installation.get("id")) is not int
                or installation["id"] != target.installation_id
                or type(installation.get("app_id")) is not int
                or installation.get("app_id") != target.app_id
                or installation.get("app_slug") != target.app_slug
                or "suspended_at" not in installation or installation["suspended_at"] is not None):
            raise GitHubError("pull_branch_update_installation_mismatch")
        self.cleanup_state = "uncertain"  # A lost mint response can leave a live token.
        try:
            envelope = self._send_json(
                "POST", f"/app/installations/{target.installation_id}/access_tokens",
                authorization=f"Bearer {jwt_value}", body={
                    "repository_ids": [target.repository_id],
                    "permissions": dict(PULL_BRANCH_UPDATE_PERMISSIONS),
                },
            )
        except GitHubError as error:
            if error.code in {"github_invalid_request", "github_permission_denied"}:
                # A definite rejection issued nothing. The usual cause is an
                # installation without contents:write; report it, never widen.
                self.cleanup_state = "not_needed"
                raise GitHubError(
                    "pull_branch_update_permission_unavailable", details=error.details,
                ) from None
            raise
        # Retain the token before validating the envelope so close_publisher()
        # also revokes an overprivileged or wrongly scoped issued credential.
        if _valid_bearer(envelope.get("token")):
            self._update_token = str(envelope["token"])
            self.cleanup_state = "pending"
        self._update_credential = self._verify_installation_token_response(envelope, now)
        if (self._update_token is None
                or self._update_credential.repository_node_id != target.repository_node_id):
            raise GitHubError("pull_branch_update_repository_mismatch")
        bot = self._update_get("/users/" + quote(target.bot_login, safe=""))
        self._require_bot(bot)
        self._require_repository()
        self._update_ready = True

    def _installation_token(self) -> str:
        # Never refresh: cleanup owns exactly the one credential minted above.
        if (self._update_token is None or self._update_credential is None
                or self._update_credential.expires_at <= self._clock()):
            raise GitHubError("pull_branch_update_token_unavailable")
        return self._update_token

    def _installation_credentials(self) -> _CachedToken:
        # Inherited operations must not mint a second, untracked credential.
        raise GitHubError("pull_branch_update_token_unavailable")

    def _require_bot(self, value: Mapping[str, Any]) -> None:
        target = self.target
        if (type(value.get("id")) is not int or value["id"] != target.bot_id
                or value.get("node_id") != target.bot_node_id
                or value.get("login") != target.bot_login or value.get("type") != "Bot"):
            raise GitHubError("pull_branch_update_bot_mismatch")

    def _update_get(self, path: str) -> Mapping[str, Any]:
        target = self.target
        allowed = {
            target.prefix,
            "/users/" + quote(target.bot_login, safe=""),
            f"{target.prefix}/pulls/{target.pr_number}",
            f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}",
            f"{target.prefix}/branches/{quote(target.base_ref, safe='')}",
        }
        commit = re.fullmatch(re.escape(target.prefix) + r"/git/commits/[0-9a-f]{40}", path)
        if path not in allowed and commit is None:
            raise GitHubError("github_request_not_allowed")
        return self._send_json("GET", path, authorization=f"Bearer {self._installation_token()}",
                               body=None)

    def _require_repository(self) -> None:
        target = self.target
        repository = self._update_get(target.prefix)
        if (type(repository.get("id")) is not int or repository["id"] != target.repository_id
                or repository.get("node_id") != target.repository_node_id
                or repository.get("full_name") != f"{target.owner}/{target.repository}"):
            raise GitHubError("pull_branch_update_repository_mismatch")
        if repository.get("default_branch") != target.base_ref:
            raise GitHubError("pull_branch_update_base_not_default")

    def _same_repository(self, repo: Any) -> bool:
        target = self.target
        return (isinstance(repo, Mapping) and type(repo.get("id")) is int
                and repo["id"] == target.repository_id
                and repo.get("node_id") == target.repository_node_id)

    def _require_pull_identity(self, pull: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        target = self.target
        base, head = pull.get("base"), pull.get("head")
        if not isinstance(base, Mapping) or not isinstance(head, Mapping):
            raise GitHubError("pull_branch_update_target_malformed")
        if (type(pull.get("number")) is not int or pull["number"] != target.pr_number
                or pull.get("node_id") != target.pr_node_id):
            raise GitHubError("pull_branch_update_target_mismatch")
        if not self._same_repository(base.get("repo")):
            raise GitHubError("pull_branch_update_repository_mismatch")
        if not self._same_repository(head.get("repo")):
            raise GitHubError("pull_branch_update_fork_refused")
        if pull.get("state") != "open" or pull.get("merged") is not False:
            raise GitHubError("pull_branch_update_not_open")
        head_ref = head.get("ref")
        if not isinstance(head_ref, str) or not _AGENT_HEAD.fullmatch(head_ref):
            raise GitHubError("pull_branch_update_head_not_agent")
        if head_ref != target.head_ref:
            raise GitHubError("pull_branch_update_head_moved")
        if base.get("ref") != target.base_ref:
            raise GitHubError("pull_branch_update_base_ref_changed")
        return base, head

    def require_target(self) -> None:
        """Every pre-write condition; raises with a reason, never writes."""
        if not self._update_ready:
            raise GitHubError("pull_branch_update_publisher_unverified")
        target = self.target
        self._require_repository()
        _, head = self._require_pull_identity(
            self._update_get(f"{target.prefix}/pulls/{target.pr_number}")
        )
        if head.get("sha") != target.head_sha:
            raise GitHubError("pull_branch_update_head_moved")
        ref = self._update_get(f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}")
        obj = ref.get("object")
        if (ref.get("ref") != f"refs/heads/{target.base_ref}" or not isinstance(obj, Mapping)
                or obj.get("type") != "commit" or obj.get("sha") != target.base_sha):
            raise GitHubError("pull_branch_update_base_moved")
        branch = self._update_get(f"{target.prefix}/branches/{quote(target.base_ref, safe='')}")
        commit = branch.get("commit")
        if branch.get("name") != target.base_ref or branch.get("protected") is not True:
            raise GitHubError("pull_branch_update_base_unprotected")
        if not isinstance(commit, Mapping) or commit.get("sha") != target.base_sha:
            raise GitHubError("pull_branch_update_base_moved")

    def update(self) -> PullBranchUpdateResult:
        """Refuse, or send exactly one PUT and report what was observed."""
        if self._update_called:
            raise GitHubError("pull_branch_update_already_attempted")
        if not self._update_ready:
            raise GitHubError("pull_branch_update_publisher_unverified")
        self._update_called = True
        target = self.target
        try:
            self.require_target()
        except GitHubError as error:
            return PullBranchUpdateResult("refused", None, None, error.code)
        # Recorded before sending: a lost or malformed response may still have
        # started GitHub's asynchronous update. The PUT is never repeated.
        self.update_attempted = True
        try:
            self._send_json(
                "PUT", f"{target.prefix}/pulls/{target.pr_number}/update-branch",
                authorization=f"Bearer {self._installation_token()}",
                body={"expected_head_sha": target.head_sha},
            )
        except GitHubError as error:
            if error.code == "github_invalid_request":
                # 422: expected head mismatch, nothing to update, a conflict
                # or validation. GitHub rejects these before changing the ref.
                return PullBranchUpdateResult(
                    "refused", None, None, "pull_branch_update_rejected_422",
                )
            return PullBranchUpdateResult("uncertain", None, None, error.code)
        return self._await_effect()

    def _await_effect(self) -> PullBranchUpdateResult:
        target = self.target
        path = f"{target.prefix}/pulls/{target.pr_number}"
        deadline = self._poll_clock() + self._poll_deadline
        # The read count is bounded independently of the injected clock.
        for _ in range(int(self._poll_deadline // self._poll_interval) + 1):
            remaining = deadline - self._poll_clock()
            if remaining <= 0:
                break
            self._sleep(min(self._poll_interval, remaining))
            try:
                _, head = self._require_pull_identity(self._update_get(path))
            except GitHubError as error:
                return PullBranchUpdateResult("uncertain", None, None, error.code)
            observed = head.get("sha")
            if observed == target.head_sha:
                continue
            if not isinstance(observed, str) or not re.fullmatch(r"[0-9a-f]{40}", observed):
                return PullBranchUpdateResult(
                    "uncertain", None, None, "pull_branch_update_head_malformed",
                )
            self.observed_new_head = observed
            return self._confirm(observed)
        return PullBranchUpdateResult(
            "uncertain", None, None, "pull_branch_update_deadline_without_head_change",
        )

    def _confirm(self, new_head: str) -> PullBranchUpdateResult:
        target = self.target
        try:
            commit = self._update_get(f"{target.prefix}/git/commits/{new_head}")
        except GitHubError as error:
            return PullBranchUpdateResult("uncertain", new_head, None, error.code)
        parents = commit.get("parents")
        # A malformed entry stays in the tuple, so it can never compare equal
        # to the bound pair; filtering it out would confirm [head, junk, base].
        observed = (
            tuple(str(p.get("sha")) if isinstance(p, Mapping) else "<malformed>" for p in parents)
            if isinstance(parents, list) else None
        )
        author = commit.get("author")
        email = author.get("email") if isinstance(author, Mapping) else None
        email = email if isinstance(email, str) else None
        if commit.get("sha") != new_head:
            return PullBranchUpdateResult(
                "uncertain", new_head, observed, "pull_branch_update_commit_mismatch", email,
            )
        # Unexpected parents mean the head moved, but not to the bound head and
        # base: someone else pushed, or the base advanced. Reconciliation, not
        # a retry.
        reason = branch_update_mismatch(
            observed, email, head_sha=target.head_sha, base_sha=target.base_sha,
            bot_email=target.bot_email,
        )
        return PullBranchUpdateResult(
            "uncertain" if reason else "confirmed", new_head, observed, reason, email,
        )

    def close_publisher(self) -> None:
        token, self._update_token = self._update_token, None
        self._update_ready = False
        try:
            if token is not None:
                revoke_claim_authority_token(token, sender=self._sender, timeout=self._timeout)
                self.cleanup_state = "completed"
        except GitHubError as error:
            self.cleanup_state = ("failed" if error.code in {
                "github_authentication_failed", "github_permission_denied",
                "not_found", "github_invalid_request",
            } else "uncertain")
            raise
        except Exception:
            self.cleanup_state = "uncertain"
            raise
        finally:
            self.close()


def require_pull_integration_effect(target: OperatorCommentTarget, result_sha: str,
                                    pull: Mapping[str, Any]) -> Mapping[str, Any]:
    """Pure historical effect predicates shared by writer and bounded observer.

    Ordered commit parents are checked separately. Post-merge base.sha is not
    bound: a correct merge advances it. This does not grant mutation authority.
    """
    base, head = pull.get("base"), pull.get("head")
    merged_by = pull.get("merged_by")
    if (not isinstance(base, Mapping) or not isinstance(head, Mapping)
            or not isinstance(merged_by, Mapping)):
        raise GitHubError("pull_integration_effect_unverified")
    repository = base.get("repo")
    head_repository = head.get("repo")
    if (type(pull.get("number")) is not int or pull["number"] != target.pr_number
            or pull.get("node_id") != target.pr_node_id
            or not isinstance(repository, Mapping)
            or type(repository.get("id")) is not int
            or repository.get("id") != target.repository_id
            or repository.get("node_id") != target.repository_node_id
            or pull.get("merged") is not True
            or pull.get("state") != "closed"
            or base.get("ref") != target.base_ref
            or head.get("ref") != target.head_ref
            or head.get("sha") != target.head_sha
            or not isinstance(head_repository, Mapping)
            or type(head_repository.get("id")) is not int
            or head_repository.get("id") != target.repository_id
            or head_repository.get("node_id") != target.repository_node_id
            or pull.get("merge_commit_sha") != result_sha
            or type(merged_by.get("id")) is not int
            or merged_by.get("id") != target.bot_id
            or merged_by.get("node_id") != target.bot_node_id
            or merged_by.get("login") != target.bot_login
            or merged_by.get("type") != "Bot"):
        raise GitHubError("pull_integration_effect_unverified")
    return pull


class PullIntegrationTransport(GitHubAppTransport):
    """One mint and at most one integration of one prevalidated pull request.

    A sibling of :class:`OperatorCommentTransport` rather than a subclass:
    that class promises in its own contract that no merge mutation is
    reachable through it, and widening it would retract a guarantee other
    callers rely on. The duplication here is deliberate and bounded to the
    publisher lifecycle; the mint, envelope validation and revocation come
    from the shared base.

    The single mutation is a ``PUT`` of the bound pull request with its head
    SHA pinned. No ref, check, review, comment or content mutation is
    reachable, and the reviewed base/head parents are verified after the
    fact rather than assumed.
    """

    def __init__(self, target: OperatorCommentTarget, *, private_key_pem: bytes,
                 sender: HTTPSender | None = None, jwt_encoder: JWTEncoder | None = None,
                 clock: Clock = time.time) -> None:
        if not isinstance(target, OperatorCommentTarget):
            raise ValueError("invalid pull integration target")
        # `protected_branch` is the reviewed base ref, which is only the
        # protected branch because the caller established that before building
        # the target: `pull_integration.integrate` refuses a reviewed base that
        # is not the repository's declared default branch, and refuses again if
        # that branch does not report live protection. Construct this transport
        # from anywhere else and the name is an assumption, not a fact.
        super().__init__(
            owner=target.owner, repository=target.repository,
            repository_id=target.repository_id, protected_branch=target.base_ref,
            app_id=target.app_id, installation_id=target.installation_id,
            private_key_pem=private_key_pem, sender=sender, jwt_encoder=jwt_encoder,
            clock=clock, access_profile="pull-integration", timeout=10,
        )
        self.target = target
        self.integration_attempted = False
        self._token: str | None = None
        self._credential: _CachedToken | None = None
        self._started = False
        self._ready = False
        self.cleanup_state = "not_needed"

    def open_publisher(self) -> None:
        if self._started:
            raise GitHubError("pull_integration_already_started")
        self._started = True
        target = self.target
        now = self._clock()
        jwt_value = self._jwt_encoder(
            {"iat": int(now) - _JWT_CLOCK_SKEW_SECONDS,
             "exp": int(now) + _JWT_FUTURE_LIFETIME_SECONDS, "iss": str(target.app_id)},
            self._private_key_pem, "RS256",
        )
        if isinstance(jwt_value, bytes):
            jwt_value = jwt_value.decode("ascii")
        if not _valid_bearer(jwt_value):
            raise GitHubError("invalid_app_jwt")
        app = self._send_json("GET", "/app", authorization=f"Bearer {jwt_value}", body=None)
        if (type(app.get("id")) is not int or app["id"] != target.app_id
                or app.get("node_id") != target.app_node_id or app.get("slug") != target.app_slug):
            raise GitHubError("pull_integration_app_mismatch")
        installation = self._send_json(
            "GET", f"/app/installations/{target.installation_id}",
            authorization=f"Bearer {jwt_value}", body=None,
        )
        if (type(installation.get("id")) is not int
                or installation["id"] != target.installation_id
                or type(installation.get("app_id")) is not int
                or installation.get("app_id") != target.app_id
                or installation.get("app_slug") != target.app_slug
                or "suspended_at" not in installation or installation["suspended_at"] is not None):
            raise GitHubError("pull_integration_installation_mismatch")
        self.cleanup_state = "uncertain"  # A lost mint response can leave a live token.
        envelope = self._send_json(
            "POST", f"/app/installations/{target.installation_id}/access_tokens",
            authorization=f"Bearer {jwt_value}", body={
                "repository_ids": [target.repository_id],
                "permissions": dict(PULL_INTEGRATION_PERMISSIONS),
            },
        )
        # Retain before validating so cleanup also revokes an overprivileged
        # or wrongly scoped credential.
        if _valid_bearer(envelope.get("token")):
            self._token = str(envelope["token"])
            self.cleanup_state = "pending"
        self._credential = self._verify_installation_token_response(envelope, now)
        if (self._token is None
                or self._credential.repository_node_id != target.repository_node_id):
            raise GitHubError("pull_integration_repository_mismatch")
        bot = self._get("/users/" + quote(target.bot_login, safe=""))
        self._require_bot(bot)
        repository = self._get(target.prefix)
        if (type(repository.get("id")) is not int or repository["id"] != target.repository_id
                or repository.get("node_id") != target.repository_node_id
                or repository.get("full_name") != f"{target.owner}/{target.repository}"):
            raise GitHubError("pull_integration_repository_mismatch")
        self._ready = True

    def _require_bot(self, value: Mapping[str, Any]) -> None:
        target = self.target
        if (type(value.get("id")) is not int or value["id"] != target.bot_id
                or value.get("node_id") != target.bot_node_id
                or value.get("login") != target.bot_login or value.get("type") != "Bot"):
            raise GitHubError("pull_integration_bot_mismatch")

    def _installation_bearer(self) -> str:
        # Never refresh: cleanup owns exactly the one credential minted above.
        if (self._token is None or self._credential is None
                or self._credential.expires_at <= self._clock()):
            raise GitHubError("pull_integration_token_unavailable")
        return self._token

    def _get(self, path: str, *, api_version: str | None = None) -> Mapping[str, Any]:
        target = self.target
        allowed = {
            target.prefix,
            "/users/" + quote(target.bot_login, safe=""),
            f"{target.prefix}/pulls/{target.pr_number}",
            f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}",
        }
        commit = re.fullmatch(
            re.escape(target.prefix) + r"/git/commits/" + _SHA_PATTERN, path
        )
        if path not in allowed and commit is None:
            raise GitHubError("github_request_not_allowed")
        return self._send_json(
            "GET",
            path,
            authorization=f"Bearer {self._installation_bearer()}",
            body=None,
            api_version=api_version,
        )

    def require_target(self, *, fresh: bool) -> bool:
        if not self._ready:
            raise GitHubError("pull_integration_publisher_unverified")
        target = self.target
        pull = self._get(f"{target.prefix}/pulls/{target.pr_number}")
        base, head = pull.get("base"), pull.get("head")
        if not isinstance(base, Mapping) or not isinstance(head, Mapping):
            raise GitHubError("pull_integration_target_malformed")
        repository = base.get("repo")
        if (type(pull.get("number")) is not int or pull["number"] != target.pr_number
                or pull.get("node_id") != target.pr_node_id
                or not isinstance(repository, Mapping)
                or type(repository.get("id")) is not int
                or repository.get("id") != target.repository_id
                or repository.get("node_id") != target.repository_node_id):
            raise GitHubError("pull_integration_target_mismatch")
        ref = self._get(f"{target.prefix}/git/ref/heads/{quote(target.base_ref, safe='')}")
        obj = ref.get("object")
        if (ref.get("ref") != f"refs/heads/{target.base_ref}" or not isinstance(obj, Mapping)
                or obj.get("type") != "commit" or not isinstance(obj.get("sha"), str)
                or not re.fullmatch(_SHA_PATTERN, obj["sha"])):
            raise GitHubError("pull_integration_base_malformed")
        head_repo = head.get("repo")
        current = (pull.get("state") == "open" and pull.get("merged") is False
                   and pull.get("draft") is False
                   and base.get("ref") == target.base_ref and head.get("ref") == target.head_ref
                   and head.get("sha") == target.head_sha and obj["sha"] == target.base_sha
                   and isinstance(head_repo, Mapping) and type(head_repo.get("id")) is int
                   and head_repo.get("id") == target.repository_id
                   and head_repo.get("node_id") == target.repository_node_id)
        if fresh:
            if not current:
                raise GitHubError("pull_integration_target_moved")
            # "unstable" can reflect non-required checks. The authenticated
            # merge gate scores the required contexts and their producers;
            # GitHub still enforces branch protection on the merge request.
            # Conflicts, pending computations and other states remain refused.
            if (pull.get("mergeable") is not True
                    or pull.get("mergeable_state") not in ("clean", "unstable")):
                raise GitHubError("pull_integration_not_clean")
        return current

    def _require_merge_effect(self, result_sha: str) -> Mapping[str, Any]:
        """Read the bound pull request back under App authentication.

        The PUT response and the merge commit cannot say which branch the
        pull request pointed at when it merged. A retarget to a different
        branch sitting at the same base SHA, landing between the last
        freshness check and the mutation, yields exactly the reviewed
        parents somewhere else. This binds the PR and repository identity,
        the merged/closed state, the branch actually merged into, the
        reviewed head ref, head SHA and head repository, the merge-result
        SHA and the Coordinator actor. The head identity is bound exactly as
        the preflight binds it: a merged pull request whose head ref or head
        repository is absent, unreadable or not the reviewed one is not
        evidence that the reviewed branch landed. The post-merge `base.sha`
        is deliberately left unbound -- the merge itself advances the
        protected branch, so binding it would make every correct integration
        unverifiable.
        It is detection, not an atomic base-ref condition the endpoint
        cannot offer: evidence that disagrees -- or that cannot be read,
        which raises out of `_get` -- leaves the effect uncertain and never
        reads as a confirmed landing on the reviewed target.
        """
        target = self.target
        # Pinned: 2026-03-10 does not carry the result-SHA field this
        # readback binds. Scoped to this one read on purpose.
        pull = self._get(
            f"{target.prefix}/pulls/{target.pr_number}",
            api_version=GITHUB_EFFECT_READ_API_VERSION,
        )
        return require_pull_integration_effect(target, result_sha, pull)

    def integrate(self, *, commit_message: str) -> dict[str, Any]:
        """Integrate the bound pull request once, pinned to its reviewed head."""
        if self.integration_attempted:
            raise GitHubError("pull_integration_already_attempted")
        if not isinstance(commit_message, str) or not commit_message.strip():
            raise GitHubError("pull_integration_invalid_message")
        target = self.target
        self.require_target(fresh=True)
        # A lost or malformed response leaves the outcome uncertain, so the
        # attempt is recorded before the request and never retried.
        self.integration_attempted = True
        result = self._send_json(
            "PUT", f"{target.prefix}/pulls/{target.pr_number}/merge",
            authorization=f"Bearer {self._installation_bearer()}",
            body={"sha": target.head_sha, "merge_method": "merge",
                  "commit_message": commit_message},
        )
        if (not isinstance(result, Mapping) or result.get("merged") is not True
                or not isinstance(result.get("sha"), str)
                or not re.fullmatch(_SHA_PATTERN, result["sha"])):
            raise GitHubError("pull_integration_unconfirmed")
        commit = self._get(f"{target.prefix}/git/commits/{result['sha']}")
        if commit.get("sha") != result["sha"]:
            raise GitHubError("pull_integration_unconfirmed")
        parents = commit.get("parents")
        observed = (
            [parent.get("sha") for parent in parents if isinstance(parent, Mapping)]
            if isinstance(parents, list) else []
        )
        if observed != [target.base_sha, target.head_sha]:
            # The integration happened; its parents are not the reviewed pair.
            # Reconciliation is a human decision, not a retry.
            raise GitHubError("pull_integration_parents_unreviewed")
        # The parents are the reviewed pair; which target they landed on is a
        # separate question, and only the pull request itself can answer it.
        effect = self._require_merge_effect(result["sha"])
        base_ref = str(effect["base"]["ref"])
        merged_by = str(effect["merged_by"]["login"])
        return {"sha": result["sha"], "parents": observed,
                "pr_number": target.pr_number, "head_sha": target.head_sha,
                "base_sha": target.base_sha, "base_ref": base_ref,
                "merged_by": merged_by}

    def close_publisher(self) -> None:
        token, self._token = self._token, None
        self._ready = False
        try:
            if token is not None:
                revoke_claim_authority_token(token, sender=self._sender, timeout=self._timeout)
                self.cleanup_state = "completed"
        except GitHubError as error:
            self.cleanup_state = ("failed" if error.code in {
                "github_authentication_failed", "github_permission_denied",
                "not_found", "github_invalid_request",
            } else "uncertain")
            raise
        except Exception:
            self.cleanup_state = "uncertain"
            raise
        finally:
            self.close()


_CLAIM_SHA = re.compile(r"[0-9a-f]{40}")
_CLAIM_ID = re.compile(r"[0-9]{4}")
_CLAIM_REF_PREFIX = "refs/heads/agentic-task/claims/"
_CLAIM_REF_PATH = "/git/ref/heads/agentic-task%2Fclaims%2F"
_CLAIM_MATCHING_PATH = "/git/matching-refs/heads/agentic-task%2Fclaims%2F"
_CLAIM_RESPONSE_LIMIT = 256 * 1024
_CLAIM_TASK_LIMIT = 64 * 1024


def _valid_bearer(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.~+/=-]{1,4096}", value) is not None


def revoke_claim_authority_token(
    token: str, *, sender: HTTPSender | None = None,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """Operator revoke invocation: only the token is needed, never the App key.

    Keep this outside FixedTokenClaimTransport; it is not a child capability.
    """
    if not _valid_bearer(token):
        raise GitHubError("github_request_not_allowed")
    transport = _GitHubJSONTransport(
        sender=sender, timeout=timeout, max_response_bytes=_CLAIM_RESPONSE_LIMIT,
    )
    transport._send_json(
        "DELETE", "/installation/token", authorization=f"Bearer {token}", body=None,
    )


def _claim_id(value: object) -> str:
    if not isinstance(value, str) or _CLAIM_ID.fullmatch(value) is None:
        raise GitHubError("github_request_not_allowed")
    return value


def _claim_sha(value: object) -> str:
    if not isinstance(value, str) or _CLAIM_SHA.fullmatch(value) is None:
        raise GitHubError("github_request_not_allowed")
    return value


def _validate_claim_request(
    prefix: str, method: str, path: str, body: Mapping[str, Any] | None,
) -> None:
    """One canonical spelling per endpoint; no caller URLs or query extras."""
    if not isinstance(path, str):
        raise GitHubError("github_request_not_allowed")
    if method == "GET" and body is None:
        suffix = path.removeprefix(prefix)
        if not path.startswith(prefix):
            raise GitHubError("github_request_not_allowed")
        if (re.fullmatch(re.escape(_CLAIM_REF_PATH) + r"[0-9]{4}", suffix)
                or suffix == _CLAIM_MATCHING_PATH
                or re.fullmatch(r"/git/commits/[0-9a-f]{40}", suffix)
                or re.fullmatch(r"/contents/\.agents/tasks/[0-9]{4}\.json\?ref=[0-9a-f]{40}", suffix)):
            return
    if method == "POST" and path == prefix + "/git/refs":
        if (isinstance(body, Mapping) and set(body) == {"ref", "sha"}
                and isinstance(body["ref"], str)
                and re.fullmatch(re.escape(_CLAIM_REF_PREFIX) + r"[0-9]{4}", body["ref"])
                and isinstance(body["sha"], str) and _CLAIM_SHA.fullmatch(body["sha"])):
            return
    # GraphQL is only emitted by compare_and_swap_claim_ref, never request().
    raise GitHubError("github_request_not_allowed")


class FixedTokenClaimTransport(_GitHubJSONTransport):
    """Verified-child claim API with one fixed, parent-validated installation token.

    Construction does not authenticate a caller's arbitrary IDs: the verified
    parent must bind them to GitHub before passing this envelope. No private
    key, JWT encoder, installation mint or refresh path exists on this class.
    """

    def __init__(
        self, *, owner: str, repository: str, repository_id: int,
        repository_node_id: str, token: str, expires_at: str,
        sender: HTTPSender | None = None, clock: Clock = time.time,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if (not isinstance(owner, str) or not _REPOSITORY_COMPONENT.fullmatch(owner)
                or owner in {".", ".."}
                or not isinstance(repository, str) or not _REPOSITORY_COMPONENT.fullmatch(repository)
                or repository in {".", ".."}
                or type(repository_id) is not int or repository_id <= 0
                or not isinstance(repository_node_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", repository_node_id)
                or not _valid_bearer(token) or not 0 < timeout <= 60):
            raise GitHubError("github_request_not_allowed")
        try:
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if expiry.utcoffset() is None:
                raise ValueError
            expires = expiry.timestamp()
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise GitHubError("github_request_not_allowed") from None
        if not clock() < expires <= clock() + _MAX_INSTALLATION_TOKEN_LIFETIME_SECONDS:
            raise GitHubError("github_request_not_allowed")
        self._repo_prefix = f"/repos/{owner}/{repository}"
        self._repository_verified = False
        self._repository_id = repository_id
        self._repository_node_id = repository_node_id
        self._token = token
        self._expires_at = expires
        self._clock = clock
        self._timeout = timeout
        self._max_response_bytes = _CLAIM_RESPONSE_LIMIT
        self._sender = sender or BoundedGitHubSender(max_response_bytes=_CLAIM_RESPONSE_LIMIT)

    def _authorization(self) -> str:
        if self._clock() >= self._expires_at:
            raise GitHubError("github_request_not_allowed")
        return f"Bearer {self._token}"

    def close(self) -> None:
        if isinstance(self._sender, BoundedGitHubSender):
            self._sender.close()

    def _require_repository_binding(self) -> None:
        if self._repository_verified:
            return
        try:
            value = self._send_json(
                "GET", self._repo_prefix, authorization=self._authorization(), body=None,
            )
        except GitHubError as error:
            # A missing repository must never masquerade as an absent claim ref.
            if error.code == "not_found":
                raise GitHubError("github_claim_repository_mismatch") from None
            raise
        if (type(value.get("id")) is not int or value["id"] != self._repository_id
                or value.get("node_id") != self._repository_node_id
                or not isinstance(value.get("full_name"), str)
                or value["full_name"].casefold() != self._repo_prefix[7:].casefold()):
            raise GitHubError("github_claim_repository_mismatch")
        self._repository_verified = True

    def _request(
        self, method: str, path: str, *, body: Mapping[str, Any] | None = None,
        allow_array: bool = False,
    ) -> Any:
        _validate_claim_request(self._repo_prefix, method, path, body)
        self._require_repository_binding()
        return self._send_json(
            method, path, authorization=self._authorization(), body=body, allow_array=allow_array,
        )

    def request(
        self, method: str, path: str, *, body: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        """Object-only request; writes include existence check and readback."""
        _validate_claim_request(self._repo_prefix, method, path, body)
        if method == "POST":
            assert body is not None
            task_id = str(body["ref"]).removeprefix(_CLAIM_REF_PREFIX)
            self.create_claim_ref(task_id, str(body["sha"]))
            return {"ref": body["ref"], "object": {"type": "commit", "sha": body["sha"]}}
        value = self._request(method, path, body=body)
        suffix = path.removeprefix(self._repo_prefix)
        if suffix.startswith(_CLAIM_REF_PATH):
            self._ref_sha(value, suffix.removeprefix(_CLAIM_REF_PATH))
        elif suffix.startswith("/git/commits/"):
            if value.get("sha") != suffix.removeprefix("/git/commits/"):
                raise GitHubError("invalid_git_host_response")
        elif suffix.startswith("/contents/"):
            self._decode_task(value, suffix.split("/")[-1].split(".")[0])
        return value

    @staticmethod
    def _ref_sha(value: Mapping[str, Any], task_id: str) -> str:
        obj = value.get("object")
        if (value.get("ref") != _CLAIM_REF_PREFIX + task_id
                or not isinstance(obj, Mapping) or obj.get("type") != "commit"
                or not isinstance(obj.get("sha"), str) or not _CLAIM_SHA.fullmatch(obj["sha"])):
            raise GitHubError("invalid_git_host_response")
        return str(obj["sha"])

    def read_claim_ref(self, task_id: str) -> str | None:
        """Absent ref is None; authentication and malformed responses still fail."""
        _claim_id(task_id)
        try:
            value = self._request("GET", self._repo_prefix + _CLAIM_REF_PATH + task_id)
        except GitHubError as error:
            if error.code == "not_found":
                return None
            raise
        return self._ref_sha(value, task_id)

    def list_claim_refs(self) -> dict[str, str]:
        values = self._request("GET", self._repo_prefix + _CLAIM_MATCHING_PATH, allow_array=True)
        if not isinstance(values, list) or len(values) > 256:
            raise GitHubError("invalid_git_host_response")
        refs: dict[str, str] = {}
        for value in values:
            ref = value.get("ref") if isinstance(value, Mapping) else None
            if not isinstance(ref, str) or not ref.startswith(_CLAIM_REF_PREFIX):
                raise GitHubError("invalid_git_host_response")
            task_id = ref.removeprefix(_CLAIM_REF_PREFIX)
            sha = self._ref_sha(value, task_id)
            if _CLAIM_ID.fullmatch(task_id) is None:
                continue  # matching-refs also returns non-task siblings
            if task_id in refs:
                raise GitHubError("invalid_git_host_response")
            refs[task_id] = sha
        return refs

    def read_commit(self, sha: str) -> Mapping[str, Any]:
        _claim_sha(sha)
        value = self._request("GET", self._repo_prefix + "/git/commits/" + sha)
        if value.get("sha") != sha:
            raise GitHubError("invalid_git_host_response")
        return value

    def read_task(self, task_id: str, sha: str) -> Mapping[str, Any]:
        """Schema-validated task at an immutable commit, with Git blob binding."""
        _claim_id(task_id)
        _claim_sha(sha)
        path = f".agents/tasks/{task_id}.json"
        value = self._request("GET", f"{self._repo_prefix}/contents/{path}?ref={sha}")
        return self._decode_task(value, task_id)

    @staticmethod
    def _decode_task(value: Mapping[str, Any], task_id: str) -> Mapping[str, Any]:
        from jsonschema import ValidationError
        from agentic_task.schema import validate_task

        path = f".agents/tasks/{task_id}.json"
        size = value.get("size")
        content = value.get("content")
        if (value.get("type") != "file" or value.get("path") != path
                or value.get("encoding") != "base64"
                or type(size) is not int or not 0 < size <= _CLAIM_TASK_LIMIT
                or not isinstance(content, str)
                or re.fullmatch(r"[A-Za-z0-9+/=\r\n]*", content) is None):
            raise GitHubError("invalid_git_host_response")
        try:
            decoded = base64.b64decode(content.replace("\r", "").replace("\n", ""), validate=True)
            if len(decoded) != size:
                raise ValueError
            blob = hashlib.sha1(f"blob {size}\0".encode() + decoded).hexdigest()
            if value.get("sha") != blob:
                raise ValueError
            task = json.loads(decoded.decode("utf-8"))
            if not isinstance(task, dict) or task.get("id") != task_id:
                raise ValueError
            validate_task(task)
        except (ValueError, UnicodeError, binascii.Error, ValidationError, RecursionError):
            raise GitHubError("invalid_git_host_response") from None
        return task

    def create_claim_ref(self, task_id: str, after_sha: str) -> str:
        return self._publish(task_id, None, after_sha)

    def compare_and_swap_claim_ref(self, task_id: str, before_sha: str, after_sha: str) -> str:
        _claim_sha(before_sha)
        if before_sha == after_sha:
            raise GitHubError("github_request_not_allowed")
        return self._publish(task_id, before_sha, after_sha)

    def _publish(self, task_id: str, before_sha: str | None, after_sha: str) -> str:
        _claim_id(task_id)
        _claim_sha(after_sha)
        # Object creation belongs to the ordinary feature-branch push.
        self.read_commit(after_sha)
        observed = self.read_claim_ref(task_id)
        if observed == after_sha:
            return after_sha  # response-loss/restart recovery, without another write
        if observed != before_sha:
            self._moved(observed)
        mutation_error: GitHubError | None = None
        try:
            if before_sha is None:
                self._request("POST", self._repo_prefix + "/git/refs", body={
                    "ref": _CLAIM_REF_PREFIX + task_id, "sha": after_sha,
                })
            else:
                self._compare_and_swap(task_id, before_sha, after_sha)
        except GitHubError as error:
            # A request may have reached GitHub despite a failed response. Never
            # resend it; only an exact authoritative readback may recover it.
            # Envelope/size/redirect errors are ambiguous too: the ref may
            # already have moved. Every error from this one write is read back.
            mutation_error = error
        observed = self.read_claim_ref(task_id)
        if observed == after_sha:
            return after_sha
        if observed != before_sha:
            self._moved(observed)
        if mutation_error is not None:
            raise mutation_error
        raise GitHubError("git_host_returned_unexpected_claim_sha")

    @staticmethod
    def _moved(observed: str | None) -> None:
        if observed is not None:
            raise GitHubTargetMoved(observed)
        raise GitHubError("github_claim_ref_missing")

    def _compare_and_swap(self, task_id: str, before_sha: str, after_sha: str) -> None:
        mutation_id = f"agentic-claim-{task_id}-{before_sha}-{after_sha}"
        value = self._send_json("POST", "/graphql", authorization=self._authorization(), body={
            "query": "mutation AgenticClaimRef($input:UpdateRefsInput!){updateRefs(input:$input){clientMutationId}}",
            "variables": {"input": {
                "repositoryId": self._repository_node_id,
                "refUpdates": [{"name": _CLAIM_REF_PREFIX + task_id,
                                "beforeOid": before_sha, "afterOid": after_sha, "force": False}],
                "clientMutationId": mutation_id,
            }},
        })
        if value.get("errors") is not None:
            raise GitHubError("github_compare_and_swap_failed")
        data = value.get("data")
        update = data.get("updateRefs") if isinstance(data, Mapping) else None
        if set(value) != {"data"} or not isinstance(update, Mapping) or update.get("clientMutationId") != mutation_id:
            raise GitHubError("invalid_git_host_response")


class BoundedGitHubSender:
    """Preserve GitHub response validation with the shared bounded HTTP helper."""

    def __init__(self, *, max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
                 inherit_network_environment: bool = True) -> None:
        from agentic_task.remote import UrllibHTTPTransport
        self._transport = UrllibHTTPTransport(
            max_response_bytes=max_response_bytes,
            inherit_network_environment=inherit_network_environment,
        )

    @property
    def inherit_network_environment(self) -> bool:
        return self._transport.inherit_network_environment

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None,
                 timeout: float, max_response_bytes: int) -> HTTPResponse:
        from agentic_task.remote import HTTPRequest
        result = self._transport.send(HTTPRequest(method, url, headers, body, timeout))
        if len(result.body) > max_response_bytes:
            raise GitHubError("github_response_too_large")
        return HTTPResponse(result.status, result.headers, result.body, url)

    def close(self) -> None:
        self._transport.close()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Mapping[str, str],
        newurl: str,
    ) -> None:
        return None


def _default_https_sender(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
    max_response_bytes: int,
) -> HTTPResponse:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "api.github.com"
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise GitHubError("github_request_not_allowed")
    request = Request(url=url, data=body, headers=dict(headers), method=method)
    opener = build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            response_body = response.read(max_response_bytes + 1)
            response_url = response.geturl()
            status = response.status
            response_headers = dict(response.headers.items())
    except HTTPError as exc:
        response_body = exc.read(max_response_bytes + 1)
        response_url = exc.geturl()
        status = exc.code
        response_headers = dict(exc.headers.items()) if exc.headers is not None else {}
    except (OSError, URLError):
        raise GitHubError("github_transport_failed") from None
    if len(response_body) > max_response_bytes:
        raise GitHubError("github_response_too_large")
    return HTTPResponse(
        status=status,
        headers=response_headers,
        body=response_body,
        url=response_url,
    )


def _default_jwt_encoder(
    payload: Mapping[str, Any], private_key_pem: str | bytes, algorithm: str
) -> str | bytes:
    # PyJWT and cryptography are opt-in service dependencies.  Keeping this
    # import here preserves the dependency-free base CLI installation.
    try:
        import jwt
    except ImportError:
        raise GitHubError("github_app_dependency_missing") from None
    return jwt.encode(payload, private_key_pem, algorithm=algorithm)
