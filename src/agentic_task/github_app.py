"""Least-privilege GitHub App authentication and REST transport.

The transport is intentionally narrower than a general GitHub client.  It
can mint an installation token for one immutable repository ID and can call
only the endpoints used by :class:`agentic_task.github_integration.GitHubIntegration`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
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


class GitHubAppTransport:
    """Repository-bound installation transport for ``GitHubIntegration``.

    No caller can obtain the app JWT or cached installation token.  The only
    public operation is a repository REST request through the strict endpoint
    and request-body allowlist below.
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
        if not _REPOSITORY_COMPONENT.fullmatch(owner):
            raise ValueError("invalid GitHub repository owner")
        if not _REPOSITORY_COMPONENT.fullmatch(repository):
            raise ValueError("invalid GitHub repository name")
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
        if (
            not protected_branch
            or protected_branch.startswith("/")
            or protected_branch.endswith("/")
            or ".." in protected_branch
        ):
            raise ValueError("invalid protected branch")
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
            if access_profile in {"effect-comment", "merge-observer"}
            else _default_https_sender
        )
        self._jwt_encoder = jwt_encoder or _default_jwt_encoder
        self._clock = clock
        self._refresh_seconds = refresh_seconds
        self._timeout = timeout
        self._max_response_bytes = max_response_bytes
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
        return self._verify_installation_token_response(response, now)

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

    def _send_json(
        self,
        method: str,
        path: str,
        *,
        authorization: str,
        body: Mapping[str, Any] | None,
        allow_array: bool = False,
    ) -> Any:
        try:
            encoded_body = (
                json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
                if body is not None
                else None
            )
        except (TypeError, ValueError):
            raise GitHubError("invalid_github_request_body") from None

        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": authorization,
            "User-Agent": "multi-agentic-governance/0.6",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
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
            return {}
        try:
            decoded = json.loads(response.body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise GitHubError(
                "invalid_git_host_response", details={"method": method, "path": path}
            ) from None
        if not isinstance(decoded, Mapping) and not (allow_array and isinstance(decoded, list)):
            raise GitHubError("invalid_git_host_response", details={"method": method, "path": path})
        return decoded


class BoundedGitHubSender:
    """Preserve GitHub response validation with the shared bounded HTTP helper."""

    def __init__(self, *, max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES) -> None:
        from agentic_task.remote import UrllibHTTPTransport
        self._transport = UrllibHTTPTransport(max_response_bytes=max_response_bytes)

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
