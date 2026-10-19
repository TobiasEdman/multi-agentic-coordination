"""Fixed authenticated observations for the canonical merge gate.

Source contract: verified-gate-reader-v1, immutable blob d27d20b340f2c14a5ac9ee0b36f80d4b348d12db.
This library confers no publication or merge authority. Synthetic source tests
cannot establish operational App grants or GraphQL field visibility.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from functools import wraps
import re
import time
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, quote, urlsplit

from agentic_task import comms_protocol as canonical
from agentic_task.github_app import (
    BoundedGitHubSender,
    HTTPSender,
    _GitHubJSONTransport,
    _default_jwt_encoder,
)

READ_PERMISSIONS = {
    "administration": "read",
    "checks": "read",
    "contents": "read",
    "metadata": "read",
    "pull_requests": "read",
    "statuses": "read",
}
Q01 = "query VerifiedGatePull($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) { id nameWithOwner pullRequest(number: $number) { id number state isDraft headRefName headRefOid baseRefName mergeable reviewDecision } } }"
Q02 = "query VerifiedGateChecks($id: ID!, $after: String) { node(id: $id) { __typename ... on PullRequest { id number repository { id nameWithOwner } headRefOid baseRefName commits(last: 1) { nodes { commit { oid statusCheckRollup { contexts(first: 100, after: $after) { totalCount pageInfo { hasNextPage endCursor } nodes { __typename ... on StatusContext { id context state createdAt } ... on CheckRun { id name status conclusion startedAt checkSuite { workflowRun { event workflow { name } } } } } } } } } } } }"


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise canonical.ProtocolError("verified-reader: " + reason)


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _sha(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}", value) is not None


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and not any(ord(c) < 32 for c in value)


def _timestamp(value: Any) -> datetime:
    try:
        return canonical.parse_ts(value)
    except (canonical.ProtocolError, ValueError, OverflowError):
        raise canonical.ProtocolError("verified-reader: invalid timestamp field") from None


def _branch(value: Any) -> bool:
    return (
        _text(value)
        and value != "@"
        and not value.startswith(("/", "-"))
        and not value.endswith(("/", "."))
        and not any(x in value for x in ("..", "@{", "//"))
        and re.search(r"[\s~^:?*\[\\\x7f]", value) is None
        and all(not p.startswith(".") and not p.endswith(".lock") for p in value.split("/"))
    )


@dataclass(frozen=True)
class AppIdentity:
    app_id: int
    node_id: str
    slug: str
    private_key_pem: bytes = field(repr=False)

    def __post_init__(self) -> None:
        _require(
            _positive(self.app_id)
            and _text(self.node_id)
            and _text(self.slug)
            and type(self.private_key_pem) is bytes
            and bool(self.private_key_pem),
            "invalid explicit App identity",
        )


@dataclass(frozen=True)
class ReviewTarget:
    owner: str
    repository: str
    repository_id: int
    repository_node_id: str
    number: int
    pull_id: int
    pull_node_id: str
    head_sha: str
    base_ref: str

    def __post_init__(self) -> None:
        _require(
            all(
                isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", v) and v not in {".", ".."}
                for v in (self.owner, self.repository)
            ),
            "invalid repository name",
        )
        _require(
            all(_positive(v) for v in (self.repository_id, self.number, self.pull_id))
            and _text(self.repository_node_id)
            and _text(self.pull_node_id)
            and _sha(self.head_sha)
            and _branch(self.base_ref),
            "invalid target expectations",
        )

    @property
    def repo(self) -> str:
        return f"{self.owner}/{self.repository}"


def _evidence_read(method: Callable) -> Callable:
    """A canonical collector may catch an error, but cannot clear its taint."""

    @wraps(method)
    def guarded(self: VerifiedGateReader, *args: Any, **kwargs: Any) -> Any:
        try:
            _require(self._active and not self._failed, "evidence session unavailable")
            return method(self, *args, **kwargs)
        except Exception:
            self._failed = True
            raise

    return guarded


class VerifiedGateReader:
    """One-use reader with explicit credentials, fixed operations and cleanup.

    ``sender`` and clocks permit synthetic source verification. Production uses
    its own bounded sender with network-environment inheritance disabled.
    Call ``merge_gate_reading(None, None, reader=reader)`` for the canonical gate.
    """

    def __init__(
        self,
        target: ReviewTarget,
        *,
        reviewer: AppIdentity,
        runtime: str,
        read_app: AppIdentity,
        installation_id: int,
        sender: HTTPSender | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        _require(
            type(target) is ReviewTarget
            and type(reviewer) is AppIdentity
            and type(read_app) is AppIdentity
            and _positive(installation_id),
            "invalid reader configuration",
        )
        _require(
            runtime in canonical.RUNTIME_APP_SLUGS
            and reviewer.slug == canonical.RUNTIME_APP_SLUGS[runtime],
            "reviewer identity mismatch",
        )
        self._target = target
        self._runtime = runtime
        self._reviewer, self._app = reviewer, read_app
        self._installation_id = installation_id
        self._clock, self._monotonic = clock, monotonic
        self._sender = sender
        self._transport: _GitHubJSONTransport | None = None
        self._started = False
        self._active = False
        self._mint_attempted = False
        self._token: str | None = None
        self._expires = 0.0
        self._failed = False
        self._requests = self._bytes = 0
        self._start = 0.0
        self._selected: dict | None = None
        self._carrier: dict | None = None
        self._allowed_merge: str | None = None
        self._live: str | None = None
        self.cleanup_status = "not-attempted"
        self.read_at: str | None = None
        self.failure_reason: str | None = None

    @property
    def target(self) -> ReviewTarget:
        return self._target

    @property
    def runtime(self) -> str:
        return self._runtime

    @property
    def work_object(self) -> str:
        return f"{self.target.repo}#{self.target.number}"

    @property
    def selected_verdict(self) -> dict:
        """Detached selected evidence after complete reads and token cleanup.

        This is not an allowed result: the canonical evaluator can refuse a
        fully collected snapshot. Require ``allowed is True`` from the same
        ``merge_gate_reading`` invocation before using its selected evidence.
        """
        _require(
            not self._active
            and not self._failed
            and self.read_at is not None
            and self.cleanup_status == "completed"
            and self._selected is not None,
            "selected verdict evidence unavailable",
        )
        return deepcopy(self._selected)

    def _path(self, suffix: str = "") -> str:
        return f"/repos/{self.target.repo}" + suffix

    def _budget(self) -> float:
        remaining = 120.0 - (self._monotonic() - self._start)
        _require(self._active and not self._failed, "evidence session unavailable")
        _require(math.isfinite(remaining) and remaining > 0, "evidence wall-time limit")
        _require(self._requests < 256, "evidence request limit")
        if self._token is not None:
            _require(self._clock() < self._expires, "read token expired")
        return min(15.0, remaining)

    def _send(
        self,
        method: str,
        path: str,
        *,
        authorization: str | None = None,
        body: dict | None = None,
        array: bool = False,
        version: str | None = None,
        cleanup: bool = False,
    ) -> Any:
        # Only fixed private operation builders call this method. No public
        # generic request method, URL, query or bearer is accepted.
        try:
            timeout = 15.0 if cleanup else self._budget()
            if not cleanup:
                self._requests += 1
            if (
                method == "POST"
                and path == f"/app/installations/{self._installation_id}/access_tokens"
            ):
                _require(not self._mint_attempted, "mint already attempted")
                self._mint_attempted = True
            assert self._transport is not None
            self._transport._timeout = timeout
            envelope = self._transport._send_json_response(
                method,
                path,
                authorization=authorization or f"Bearer {self._token}",
                body=body,
                allow_array=array,
                api_version=version,
            )
            if (
                method == "POST"
                and path == f"/app/installations/{self._installation_id}/access_tokens"
            ):
                token = envelope.data.get("token")
                if isinstance(token, str) and token and not any(c.isspace() for c in token):
                    self._token = token
            if not cleanup:
                self._bytes += envelope.response_bytes
                _require(self._bytes <= 32 * 1024 * 1024, "aggregate response byte limit")
                _require(self._monotonic() - self._start <= 120, "evidence wall-time limit")
            return envelope
        except Exception as error:
            if not cleanup:
                self._failed = True
            if isinstance(error, canonical.ProtocolError):
                raise
            code = getattr(error, "code", "")
            reason = (
                code
                if code
                in {
                    "github_permission_denied",
                    "github_authentication_failed",
                    "not_found",
                    "github_response_too_large",
                    "github_redirect_denied",
                }
                else "primary read failed or exceeded bounds"
            )
            raise canonical.ProtocolError("verified-reader: " + reason) from None

    def _get(self, path: str, *, version: str | None = None) -> dict:
        return self._send("GET", path, version=version).data

    def _jwt(self, app: AppIdentity) -> str:
        now = int(self._clock())
        try:
            token = _default_jwt_encoder(
                {"iat": now - 60, "exp": now + 300, "iss": str(app.app_id)},
                app.private_key_pem,
                "RS256",
            )
        except Exception:
            raise canonical.ProtocolError("verified-reader: explicit App key unusable") from None
        return token.decode("ascii") if isinstance(token, bytes) else token

    def _app_identity(self, app: AppIdentity) -> str:
        jwt = self._jwt(app)
        actual = self._send("GET", "/app", authorization=f"Bearer {jwt}").data
        _require(
            type(actual.get("id")) is int
            and actual["id"] == app.app_id
            and actual.get("node_id") == app.node_id
            and actual.get("slug") == app.slug,
            "authenticated App identity mismatch",
        )
        return jwt

    @contextmanager
    def session(self) -> Iterator[None]:
        _require(not self._started, "reader is single-use")
        self._started = self._active = True
        self._start = self._monotonic()
        if self._sender is None:
            self._sender = BoundedGitHubSender(inherit_network_environment=False)
        self._transport = _GitHubJSONTransport(sender=self._sender)
        try:
            self._app_identity(self._reviewer)
            jwt = self._app_identity(self._app)
            installation = self._send(
                "GET", f"/app/installations/{self._installation_id}", authorization=f"Bearer {jwt}"
            ).data
            _require(
                type(installation.get("id")) is int
                and installation["id"] == self._installation_id
                and type(installation.get("app_id")) is int
                and installation["app_id"] == self._app.app_id
                and installation.get("app_slug") == self._app.slug
                and "suspended_at" in installation
                and installation["suspended_at"] is None,
                "installation identity or suspension mismatch",
            )
            minted = self._send(
                "POST",
                f"/app/installations/{self._installation_id}/access_tokens",
                authorization=f"Bearer {jwt}",
                body={
                    "repository_ids": [self.target.repository_id],
                    "permissions": dict(READ_PERMISSIONS),
                },
            ).data
            # Capture before validating the credential envelope; rejected scope
            # must still be revocable. Never put this value in diagnostics.
            token = minted.get("token")
            if isinstance(token, str) and token and not any(c.isspace() for c in token):
                self._token = token
            _require(self._token is not None, "missing usable minted token")
            self._expires = _timestamp(minted.get("expires_at")).timestamp()
            _require(
                self._clock() < self._expires <= self._clock() + 3660, "invalid read-token expiry"
            )
            _require(
                minted.get("permissions") == READ_PERMISSIONS, "read-token permission mismatch"
            )
            repos = minted.get("repositories")
            _require(
                isinstance(repos, list) and len(repos) == 1, "read-token repository count mismatch"
            )
            self._repository(repos[0], require_default=False)
            self._repository(self._get(self._path()), require_default=True)
            self._pull(self._get(self._path(f"/pulls/{self.target.number}")))
            yield
        except Exception as error:
            self._failed = True
            self.failure_reason = (
                str(error)
                if isinstance(error, canonical.ProtocolError)
                else "verified-reader: malformed primary evidence"
            )
            if self._token:
                self.failure_reason = self.failure_reason.replace(self._token, "[redacted]")
            raise
        finally:
            if self._mint_attempted:
                self.cleanup_status = "uncertain"
                if self._token is not None:
                    try:
                        self._send("DELETE", "/installation/token", cleanup=True)
                        self.cleanup_status = "completed"
                    except Exception:
                        self.cleanup_status = "failed"
            self._active = False
            self._token = None
            close = getattr(self._sender, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    self.cleanup_status = "failed"

    def _repository(self, data: Any, *, require_default: bool) -> None:
        _require(
            isinstance(data, dict)
            and type(data.get("id")) is int
            and data["id"] == self.target.repository_id
            and data.get("node_id") == self.target.repository_node_id
            and data.get("full_name") == self.target.repo,
            "repository identity mismatch",
        )
        if require_default:
            _require(
                data.get("default_branch") == self.target.base_ref, "base is not the default branch"
            )

    def _pull(self, data: dict) -> dict:
        t = self.target
        _require(
            type(data.get("id")) is int
            and data["id"] == t.pull_id
            and data.get("node_id") == t.pull_node_id
            and type(data.get("number")) is int
            and data["number"] == t.number
            and data.get("state") == "open"
            and data.get("draft") is False
            and data.get("merged") is False,
            "pull identity or state mismatch",
        )
        for side in ("base", "head"):
            obj = data.get(side)
            _require(isinstance(obj, dict), "missing pull ref")
            repo = obj.get("repo")
            _require(
                isinstance(repo, dict)
                and type(repo.get("id")) is int
                and repo["id"] == t.repository_id
                and repo.get("node_id") == t.repository_node_id,
                "fork or missing pull repository identity",
            )
        _require(
            data["head"].get("sha") == t.head_sha
            and _text(data["head"].get("ref"))
            and data["base"].get("ref") == t.base_ref,
            "pull target tuple changed",
        )
        return data

    @_evidence_read
    def bind_verdict(self, verdict: dict) -> None:
        _require(
            verdict["work_object"] == self.work_object
            and verdict["head_sha"] == self.target.head_sha
            and verdict["base_ref_name"] == self.target.base_ref
            and verdict["reviewer_runtime"] == self.runtime
            and verdict["author_runtime"] != self.runtime,
            "selected verdict target or reviewer mismatch",
        )
        self._selected = dict(verdict)

    def _next_page(
        self, headers: dict, path: str, page: int, size: int, expected_last: int | None,
    ) -> tuple[int | None, int | None]:
        links = [v for k, v in headers.items() if k.lower() == "link"]
        _require(len(links) <= 1, "duplicate Link header")
        relations: dict[str, int] = {}
        for part in links[0].split(",") if links else []:
            match = re.fullmatch(r'\s*<([^<>]+)>;\s*rel="(next|prev|first|last)"\s*', part)
            _require(match is not None, "malformed pagination metadata")
            url, rel = match.groups()
            parsed = urlsplit(url)
            alias = f"/repositories/{self.target.repository_id}" + path[len(self._path()) :]
            _require(
                parsed.scheme == "https"
                and parsed.netloc == "api.github.com"
                and not parsed.fragment
                and parsed.path in {path, alias},
                "foreign pagination route",
            )
            pairs = parse_qsl(parsed.query, keep_blank_values=True)
            query = dict(pairs)
            _require(
                len(pairs) == 2
                and len(query) == 2
                and query.get("per_page") == str(size)
                and re.fullmatch(r"[1-9][0-9]*", query.get("page", "")) is not None,
                "pagination query mismatch",
            )
            n = int(query["page"])
            _require(
                rel not in relations and 1 <= n <= 100, "duplicate or excessive pagination relation"
            )
            relations[rel] = n
        if "next" in relations:
            _require(relations["next"] == page + 1, "pagination did not advance")
        _require("prev" not in relations or relations["prev"] == page - 1, "invalid previous page")
        _require("first" not in relations or relations["first"] == 1, "invalid first page")
        last = relations.get("last")
        _require(
            last is None or expected_last is None or last == expected_last,
            "pagination last page changed",
        )
        expected_last = last if last is not None else expected_last
        if expected_last is not None:
            _require(expected_last >= page, "invalid last page")
            _require(
                ("next" in relations) == (page < expected_last),
                "conflicting or incomplete pagination metadata",
            )
        return relations.get("next"), expected_last

    def _collection(self, suffix: str, *, field: str | None = None, cap: int = 10001) -> list:
        path = self._path(suffix)
        result: list = []
        ids: set[int] = set()
        total: int | None = None
        last_page: int | None = None
        for page in range(1, 101):
            envelope = self._send("GET", f"{path}?per_page=100&page={page}", array=field is None)
            data = envelope.data
            items = data if field is None else data.get(field)
            _require(
                isinstance(items, list)
                and len(items) <= 100
                and all(isinstance(item, dict) for item in items),
                "malformed collection page",
            )
            if field is not None:
                count = data.get("total_count")
                _require(
                    type(count) is int
                    and 0 <= count <= 10000
                    and (total is None or total == count),
                    "collection count drift",
                )
                total = count
            for item in items:
                if suffix.endswith(("/comments", "/check-runs")):
                    identity = item.get("id")
                    _require(
                        _positive(identity) and identity not in ids,
                        "missing or repeated collection identity",
                    )
                    ids.add(identity)
            result.extend(items)
            _require(len(result) <= 10000 and len(result) < cap, "collection item limit")
            next_page, last_page = self._next_page(envelope.headers, path, page, 100, last_page)
            if next_page is None:
                _require(total is None or total == len(result), "incomplete collection count")
                return result
            _require(bool(items), "empty intermediate collection page")
        raise canonical.ProtocolError("verified-reader: collection page limit")

    @_evidence_read
    def comments(self) -> list:
        return self._collection(f"/issues/{self.target.number}/comments")

    @_evidence_read
    def carrier(self, identifier: int) -> dict:
        _require(
            self._selected is not None
            and _positive(identifier)
            and self._selected["durable_ref"].endswith(f"#issuecomment-{identifier}"),
            "carrier was not selected by canonical discovery",
        )
        data = self._get(self._path(f"/issues/comments/{identifier}"))
        _require(type(data.get("id")) is int and data["id"] == identifier, "carrier id mismatch")
        if self._carrier is not None:
            _require(data.get("body") == self._carrier.get("body"), "selected carrier body changed")
        return data

    @_evidence_read
    def remember_carrier(self, verdict: dict, comments: list) -> None:
        matches = [c for c in comments if c.get("html_url") == verdict["durable_ref"]]
        _require(len(matches) == 1, "selected carrier is ambiguous")
        self._carrier = dict(matches[0])

    @_evidence_read
    def branch(self) -> dict:
        data = self._get(self._path(f"/branches/{quote(self.target.base_ref, safe='')}"))
        _require(
            data.get("name") == self.target.base_ref
            and data.get("protected") is True
            and isinstance(data.get("commit"), dict)
            and _sha(data["commit"].get("sha")),
            "base branch is not exactly protected",
        )
        return data

    @_evidence_read
    def protection(self) -> dict:
        return self._get(self._path(f"/branches/{quote(self.target.base_ref, safe='')}/protection"))

    @_evidence_read
    def rules(self) -> list:
        return self._collection(f"/rules/branches/{quote(self.target.base_ref, safe='')}")

    @_evidence_read
    def live_base(self) -> dict:
        data = self._get(self._path(f"/git/ref/heads/{quote(self.target.base_ref, safe='')}"))
        obj = data.get("object")
        _require(
            data.get("ref") == f"refs/heads/{self.target.base_ref}"
            and isinstance(obj, dict)
            and obj.get("type") == "commit"
            and _sha(obj.get("sha")),
            "invalid live base ref",
        )
        self._live = obj["sha"]
        return data

    def _suite_count(self, sha: str) -> int:
        data = self._get(self._path(f"/commits/{sha}/check-suites?per_page=1&page=1"))
        count, suites = data.get("total_count"), data.get("check_suites")
        _require(
            type(count) is int
            and 0 <= count < 1000
            and isinstance(suites, list)
            and len(suites) == min(count, 1),
            "check-suite cap or unreadable count",
        )
        _require(
            all(
                isinstance(s, dict) and _positive(s.get("id")) and s.get("head_sha") == sha
                for s in suites
            ),
            "check-suite head mismatch",
        )
        return count

    @_evidence_read
    def check_runs(self, sha: str) -> list:
        _require(
            sha == self.target.head_sha
            or (self._allowed_merge is not None and sha == self._allowed_merge),
            "check SHA is not authenticated",
        )
        before = self._suite_count(sha)
        result = self._collection(f"/commits/{sha}/check-runs", field="check_runs")
        _require(self._suite_count(sha) == before, "check-suite count changed")
        return result

    @_evidence_read
    def compare(self, reviewed: str, live: str) -> dict:
        _require(
            self._selected is not None
            and reviewed == self._selected["base_sha"]
            and _sha(reviewed)
            and live == self._live
            and _sha(live)
            and reviewed != live,
            "comparison tuple not authenticated",
        )
        data = self._get(self._path(f"/compare/{reviewed}...{live}?per_page=100&page=1"))
        total, commits, files = data.get("total_commits"), data.get("commits"), data.get("files")
        _require(
            data.get("status") == "ahead"
            and type(total) is int
            and 1 <= total <= 100
            and isinstance(commits, list)
            and len(commits) == total
            and all(isinstance(c, dict) and _sha(c.get("sha")) for c in commits)
            and commits[-1]["sha"] == live
            and len({c["sha"] for c in commits}) == total
            and isinstance(files, list)
            and 0 < len(files) < 300,
            "incomplete comparison span",
        )
        return data

    @_evidence_read
    def files(self) -> list:
        return self._collection(f"/pulls/{self.target.number}/files", cap=3000)

    @_evidence_read
    def pull_for_merge(self) -> dict:
        data = self._pull(
            self._get(self._path(f"/pulls/{self.target.number}"), version="2022-11-28")
        )
        merge = data.get("merge_commit_sha")
        _require(_sha(merge), "missing test-merge SHA")
        self._allowed_merge = merge
        return data

    @_evidence_read
    def commit(self, sha: str) -> dict:
        _require(
            self._allowed_merge is not None and sha == self._allowed_merge,
            "merge SHA not authenticated",
        )
        return self._get(self._path(f"/git/commits/{sha}"))

    def _graphql(self, query: str, operation: str, variables: dict) -> dict:
        data = self._send(
            "POST",
            "/graphql",
            body={
                "query": query,
                "operationName": operation,
                "variables": variables,
            },
        ).data
        _require(
            "errors" not in data and isinstance(data.get("data"), dict),
            "GraphQL fields unavailable under fixed read profile",
        )
        return data["data"]

    def _gql_identity(self, pull: Any, repo: Any) -> dict:
        t = self.target
        _require(
            isinstance(repo, dict)
            and repo.get("id") == t.repository_node_id
            and repo.get("nameWithOwner") == t.repo
            and isinstance(pull, dict)
            and pull.get("id") == t.pull_node_id
            and type(pull.get("number")) is int
            and pull["number"] == t.number
            and pull.get("headRefOid") == t.head_sha
            and pull.get("baseRefName") == t.base_ref,
            "GraphQL target tuple mismatch",
        )
        return pull

    @_evidence_read
    def pull_view(self) -> dict:
        root = self._graphql(
            Q01,
            "VerifiedGatePull",
            {
                "owner": self.target.owner,
                "name": self.target.repository,
                "number": self.target.number,
            },
        )
        repo = root.get("repository")
        pull = self._gql_identity(repo.get("pullRequest") if isinstance(repo, dict) else None, repo)
        _require(
            pull.get("state") == "OPEN"
            and pull.get("isDraft") is False
            and _text(pull.get("headRefName"))
            and pull.get("mergeable") in {"MERGEABLE", "CONFLICTING", "UNKNOWN"},
            "GraphQL pull state unavailable",
        )
        _require(
            "reviewDecision" in pull
            and pull["reviewDecision"]
            in {None, "APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"},
            "GraphQL reviewDecision unavailable",
        )
        return dict(pull, reviewDecision=pull["reviewDecision"] or "")

    @_evidence_read
    def rollup(self) -> list:
        result: list = []
        ids: set[str] = set()
        cursors: set[str] = set()
        cursor = None
        total = None
        for _ in range(100):
            root = self._graphql(
                Q02, "VerifiedGateChecks", {"id": self.target.pull_node_id, "after": cursor}
            )
            node = root.get("node")
            pull = self._gql_identity(
                node, node.get("repository") if isinstance(node, dict) else None
            )
            _require(pull.get("__typename") == "PullRequest", "unexpected GraphQL target type")
            commits = pull.get("commits")
            commits = commits.get("nodes") if isinstance(commits, dict) else None
            _require(
                isinstance(commits, list) and len(commits) == 1 and isinstance(commits[0], dict),
                "missing last commit",
            )
            commit = commits[0].get("commit")
            _require(
                isinstance(commit, dict)
                and commit.get("oid") == self.target.head_sha
                and "statusCheckRollup" in commit,
                "rollup commit mismatch",
            )
            rollup = commit["statusCheckRollup"]
            if rollup is None:
                _require(cursor is None, "rollup disappeared during pagination")
                return []
            conn = rollup.get("contexts") if isinstance(rollup, dict) else None
            _require(isinstance(conn, dict), "missing contexts connection")
            count, info, items = conn.get("totalCount"), conn.get("pageInfo"), conn.get("nodes")
            _require(
                type(count) is int
                and 0 <= count <= 10000
                and (total is None or total == count)
                and isinstance(info, dict)
                and type(info.get("hasNextPage")) is bool
                and "endCursor" in info
                and (info["endCursor"] is None or isinstance(info["endCursor"], str))
                and isinstance(items, list)
                and len(items) <= 100,
                "incomplete GraphQL connection",
            )
            total = count
            for item in items:
                _require(
                    isinstance(item, dict) and _text(item.get("id")) and item["id"] not in ids,
                    "missing or repeated GraphQL node",
                )
                ids.add(item["id"])
            result.extend(items)
            _require(len(result) <= total, "GraphQL count exceeded")
            if not info["hasNextPage"]:
                _require(len(result) == total, "GraphQL collection incomplete")
                return _normalize_checks(result)
            cursor = info["endCursor"]
            _require(
                bool(items) and _text(cursor) and cursor not in cursors,
                "GraphQL cursor did not advance",
            )
            cursors.add(cursor)
        raise canonical.ProtocolError("verified-reader: GraphQL page limit")

    @_evidence_read
    def finish(self, expected_base: str) -> tuple[dict, str]:
        _require(not self._failed, "incomplete evidence cannot receive a timestamp")
        self._pull(self._get(self._path(f"/pulls/{self.target.number}")))
        view = self.pull_view()
        _require(
            self.live_base()["object"]["sha"] == expected_base, "live base changed during evidence"
        )
        _require(not self._failed and self._clock() < self._expires, "evidence expired")
        self.read_at = (
            datetime.fromtimestamp(self._clock(), timezone.utc).isoformat().replace("+00:00", "Z")
        )
        return view, self.read_at


def _normalize_checks(items: list[dict]) -> list[dict]:
    buckets = {
        v: k
        for k, values in {
            "pass": ["SUCCESS"],
            "skipping": ["SKIPPED", "NEUTRAL"],
            "fail": ["ERROR", "FAILURE", "TIMED_OUT", "ACTION_REQUIRED"],
            "cancel": ["CANCELLED"],
            "pending": [
                "EXPECTED",
                "REQUESTED",
                "WAITING",
                "QUEUED",
                "PENDING",
                "IN_PROGRESS",
                "STALE",
                "STARTUP_FAILURE",
                "",
            ],
        }.items()
        for v in values
    }
    winners: dict[tuple[str, str], tuple[float, str, set[str]]] = {}
    components: dict[str, tuple[str, str, str]] = {}
    for item in items:
        typ = item.get("__typename")
        if typ == "StatusContext":
            name, state = item.get("context"), item.get("state")
            _require(
                state in {"EXPECTED", "ERROR", "FAILURE", "PENDING", "SUCCESS"}
                and "createdAt" in item,
                "unknown status context enum or metadata",
            )
            _timestamp(item["createdAt"])
            key, started = (typ, name), float("-inf")
        elif typ == "CheckRun":
            name, status = item.get("name"), item.get("status")
            _require(
                status in {"COMPLETED", "IN_PROGRESS", "QUEUED", "REQUESTED", "WAITING", "PENDING"}
                and "conclusion" in item
                and "startedAt" in item,
                "unknown check-run status or metadata",
            )
            conclusion = item["conclusion"]
            _require(
                conclusion is None
                or conclusion
                in {
                    "ACTION_REQUIRED",
                    "CANCELLED",
                    "FAILURE",
                    "NEUTRAL",
                    "SKIPPED",
                    "STALE",
                    "STARTUP_FAILURE",
                    "SUCCESS",
                    "TIMED_OUT",
                },
                "unknown check-run conclusion",
            )
            state = (conclusion or "") if status == "COMPLETED" else status
            started = (
                float("-inf")
                if item["startedAt"] is None
                else _timestamp(item["startedAt"]).timestamp()
            )
            suite = item.get("checkSuite")
            _require(
                isinstance(suite, dict) and "workflowRun" in suite, "workflow metadata unavailable"
            )
            run = suite["workflowRun"]
            workflow = event = ""
            if run is not None:
                _require(
                    isinstance(run, dict)
                    and isinstance(run.get("event"), str)
                    and isinstance(run.get("workflow"), dict)
                    and isinstance(run["workflow"].get("name"), str),
                    "workflow metadata unavailable",
                )
                workflow, event = run["workflow"]["name"], run["event"]
            _require(_text(name), "check name missing")
            parts = (name, workflow, event)
            slash = "/".join(parts)
            _require(
                slash not in components or components[slash] == parts,
                "ambiguous slash deduplication key",
            )
            components[slash] = parts
            key = (typ, slash)
        else:
            raise canonical.ProtocolError("verified-reader: unknown GraphQL check type")
        _require(_text(name) and state in buckets, "unknown check state or name")
        bucket = buckets[state]
        old = winners.get(key)
        if old is None or started > old[0]:
            winners[key] = (started, name, {bucket})
        elif started == old[0]:
            old[2].add(bucket)
    _require(
        all(len(value[2]) == 1 for value in winners.values()), "ambiguous equal-time check winner"
    )
    return [{"name": value[1], "bucket": next(iter(value[2]))} for value in winners.values()]
