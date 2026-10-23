"""Closed supplemental observations for the verified review workflow.

These observations are not a merge-gate result or mutation authority. The
canonical gate reader and its routes remain separate and unchanged.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, fields
from functools import wraps
import hashlib
import math
import re
import time
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, quote, urlsplit

from agentic_task import comms_protocol as canonical
from agentic_task.github_app import (
    BoundedGitHubSender, GITHUB_API_ORIGIN, GITHUB_EFFECT_READ_API_VERSION,
    GitHubError, HTTPSender, OperatorCommentTarget, require_pull_integration_effect,
    _GitHubJSONTransport, _default_jwt_encoder, _valid_bearer,
)
from agentic_task.review_gate_reader import AppIdentity, ReviewTarget, _branch
from agentic_task.verdict_publication import COORDINATOR_APP_SLUG, commit_runtimes, select_author

WORKFLOW_READ_PERMISSIONS = {"contents": "read", "metadata": "read", "pull_requests": "read"}
_MAX_REQUESTS = 30
_MAX_BYTES = 16 * 1024 * 1024
_MAX_SECONDS = 120.0


class WorkflowReadError(ValueError):
    """A stable refusal code; never interpolate remote data or credentials."""
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise WorkflowReadError(code)


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _sha(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _node(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_=\-]{4,128}", value) is not None


@dataclass(frozen=True)
class WorkflowTarget(ReviewTarget):
    head_ref: str
    base_sha: str

    def __post_init__(self) -> None:
        super().__post_init__()
        _require(_sha(self.head_sha) and _sha(self.base_sha) and _branch(self.head_ref)
                 and self.head_ref != self.base_ref, "workflow_target_invalid")

    @property
    def gate_target(self) -> ReviewTarget:
        return ReviewTarget(**{field.name: getattr(self, field.name) for field in fields(ReviewTarget)})


@dataclass(frozen=True)
class CoordinatorIdentity:
    app_id: int
    node_id: str
    slug: str
    installation_id: int
    bot_id: int
    bot_node_id: str

    def __post_init__(self) -> None:
        _require(all(_positive(v) for v in (self.app_id, self.installation_id, self.bot_id))
                 and _node(self.node_id) and _node(self.bot_node_id)
                 and self.slug == COORDINATOR_APP_SLUG, "workflow_coordinator_invalid")

    @property
    def bot_login(self) -> str:
        return self.slug + "[bot]"


def _evidence(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        try:
            _require(self._active and not self._failed, "workflow_session_unavailable")
            return method(self, *args, **kwargs)
        except Exception as error:
            self._failed = True
            code = error.code if isinstance(error, WorkflowReadError) else "workflow_evidence_invalid"
            self.failure_reason = code
            raise WorkflowReadError(code) from None
    return guarded


class _ExactCarrier:
    """Already-read carrier for the canonical verifier; no transport or discovery."""
    def __init__(self, comment: dict):
        self._comment = deepcopy(comment)

    def carrier(self, identifier: int) -> dict:
        _require(type(identifier) is int and identifier == self._comment["id"], "workflow_carrier_id_mismatch")
        return deepcopy(self._comment)


class WorkflowReadSession:
    """Single-use session, fixed purpose and routes, one mint and one cleanup."""
    def __init__(self, target: WorkflowTarget, *, purpose: str, runtime: str,
                 read_app: AppIdentity, installation_id: int, reviewer: AppIdentity | None = None,
                 coordinator: CoordinatorIdentity | None = None, sender: HTTPSender | None = None,
                 clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        _require(type(target) is WorkflowTarget and type(read_app) is AppIdentity
                 and _positive(installation_id) and isinstance(runtime, str)
                 and runtime in canonical.RUNTIME_APP_SLUGS and isinstance(purpose, str)
                 and purpose in {"preflight", "observe-publication", "observe-integration"},
                 "workflow_reader_configuration_invalid")
        if purpose == "preflight":
            _require(type(reviewer) is AppIdentity
                     and reviewer.slug == canonical.RUNTIME_APP_SLUGS[runtime]
                     and coordinator is None, "workflow_reader_role_mismatch")
        else:
            _require(reviewer is None and type(coordinator) is CoordinatorIdentity,
                     "workflow_reader_role_mismatch")
        self.target, self.purpose, self.runtime = target, purpose, runtime
        self._app, self._reviewer, self._coordinator = read_app, reviewer, coordinator
        self._installation_id = installation_id
        self._sender, self._clock, self._monotonic = sender, clock, monotonic
        self._transport: _GitHubJSONTransport | None = None
        self._started = self._active = self._failed = False
        self._mint_attempted = self._cleanup_attempted = False
        self._token: str | None = None
        self._expires = self._start = 0.0
        self._requests = self._bytes = 0
        self._selected_comment: int | None = None
        self._selected_merge: str | None = None
        self._used = False
        self._repository_data: dict | None = None
        self._observation: dict | None = None
        self.cleanup_status = "not-attempted"
        self.failure_reason: str | None = None

    @property
    def observation_snapshot(self) -> dict | None:
        """Detached evidence, including partial results; never fresh authority."""
        return deepcopy(self._observation)

    @property
    def work_object(self) -> str:
        return f"{self.target.repo}#{self.target.number}"

    def _path(self, suffix: str = "") -> str:
        return "/repos/" + self.target.repo + suffix

    def _pull_path(self) -> str:
        return self._path(f"/pulls/{self.target.number}")

    def _ref_path(self) -> str:
        return self._path("/git/ref/heads/" + quote(self.target.base_ref, safe=""))

    def _allow(self, method: str, path: str, body: dict | None, *, auth: str,
               cleanup: bool, version: str | None) -> None:
        allowed = False
        if cleanup:
            allowed = (method == "DELETE" and path == "/installation/token" and body is None
                       and auth == "installation" and self._token is not None
                       and not self._cleanup_attempted and version is None)
        elif auth in {"reviewer", "reader"}:
            allowed = method == "GET" and path == "/app" and body is None and version is None
            if auth == "reviewer":
                allowed = allowed and self.purpose == "preflight" and self._reviewer is not None
            else:
                if method == "GET" and path == f"/app/installations/{self._installation_id}":
                    allowed = body is None and version is None
                if method == "POST" and path == f"/app/installations/{self._installation_id}/access_tokens":
                    allowed = (body == {"repository_ids": [self.target.repository_id],
                                        "permissions": WORKFLOW_READ_PERMISSIONS}
                               and not self._mint_attempted and version is None)
        elif auth == "installation" and method == "GET" and body is None:
            fixed = {self._path(), self._pull_path(), self._ref_path()}
            if self.purpose == "preflight":
                fixed.update(self._pull_path() + f"/commits?per_page=100&page={page}" for page in range(1, 4))
            if self.purpose == "observe-publication" and self._selected_comment is not None:
                fixed.add(self._path(f"/issues/comments/{self._selected_comment}"))
            if self.purpose == "observe-integration" and self._selected_merge is not None:
                fixed.add(self._path(f"/git/commits/{self._selected_merge}"))
            expected_version = (GITHUB_EFFECT_READ_API_VERSION if self.purpose == "observe-integration"
                                and path == self._pull_path() else None)
            allowed = path in fixed and version == expected_version
        _require(allowed, "workflow_route_not_allowed")

    def _budget(self) -> float:
        _require(self._active and not self._failed, "workflow_session_unavailable")
        remaining = _MAX_SECONDS - (self._monotonic() - self._start)
        _require(math.isfinite(remaining) and remaining > 0, "workflow_time_budget_exhausted")
        _require(self._requests < _MAX_REQUESTS, "workflow_request_budget_exhausted")
        if self._token is not None:
            _require(self._clock() < self._expires, "workflow_read_token_expired")
        return min(15.0, remaining)

    def _send(self, method: str, path: str, *, auth: str = "installation", jwt: str | None = None,
              body: dict | None = None, array: bool = False, version: str | None = None,
              cleanup: bool = False):
        try:
            self._allow(method, path, body, auth=auth, cleanup=cleanup, version=version)
            timeout = 15.0 if cleanup else self._budget()
            credential = self._token if auth == "installation" else jwt
            _require(_valid_bearer(credential), "workflow_credential_unavailable")
            if not cleanup:
                self._requests += 1
            if method == "POST":
                self._mint_attempted = True
            if cleanup:
                self._cleanup_attempted = True
            _require(self._transport is not None, "workflow_session_unavailable")
            self._transport._timeout = timeout
            response = self._transport._send_json_response(
                method, path, authorization="Bearer " + credential, body=body,
                allow_array=array, api_version=version,
            )
            if method == "POST":
                token = response.data.get("token")
                if _valid_bearer(token):
                    self._token = token
            if not cleanup:
                self._bytes += response.response_bytes
                _require(self._bytes <= _MAX_BYTES, "workflow_byte_budget_exhausted")
                elapsed = self._monotonic() - self._start
                _require(math.isfinite(elapsed) and 0 <= elapsed <= _MAX_SECONDS,
                         "workflow_time_budget_exhausted")
            return response
        except Exception as error:
            if not cleanup:
                self._failed = True
            code = error.code if isinstance(error, WorkflowReadError) else "workflow_primary_read_failed"
            raise WorkflowReadError(code) from None

    def _get(self, path: str, *, version: str | None = None) -> dict:
        return self._send("GET", path, version=version).data

    def _authenticate(self, app: AppIdentity, role: str) -> str:
        try:
            now = int(self._clock())
            token = _default_jwt_encoder({"iat": now - 60, "exp": now + 300, "iss": str(app.app_id)},
                                         app.private_key_pem, "RS256")
            if isinstance(token, bytes):
                token = token.decode("ascii")
            _require(_valid_bearer(token), "workflow_app_key_unusable")
        except Exception:
            raise WorkflowReadError("workflow_app_key_unusable") from None
        actual = self._send("GET", "/app", auth=role, jwt=token).data
        _require(type(actual.get("id")) is int and actual["id"] == app.app_id
                 and actual.get("node_id") == app.node_id and actual.get("slug") == app.slug,
                 "workflow_app_identity_mismatch")
        return token

    @contextmanager
    def session(self) -> Iterator[WorkflowReadSession]:
        _require(not self._started, "workflow_reader_single_use")
        self._started = self._active = True
        self._start = self._monotonic()
        if self._sender is None:
            self._sender = BoundedGitHubSender(inherit_network_environment=False)
        self._transport = _GitHubJSONTransport(sender=self._sender, timeout=15, max_response_bytes=1024 * 1024)
        try:
            if self._reviewer is not None:
                self._authenticate(self._reviewer, "reviewer")
            jwt = self._authenticate(self._app, "reader")
            installation = self._send("GET", f"/app/installations/{self._installation_id}", auth="reader", jwt=jwt).data
            _require(type(installation.get("id")) is int and installation["id"] == self._installation_id
                     and type(installation.get("app_id")) is int and installation["app_id"] == self._app.app_id
                     and installation.get("app_slug") == self._app.slug
                     and "suspended_at" in installation and installation["suspended_at"] is None,
                     "workflow_installation_mismatch")
            minted = self._send("POST", f"/app/installations/{self._installation_id}/access_tokens",
                                auth="reader", jwt=jwt, body={"repository_ids": [self.target.repository_id],
                                                             "permissions": dict(WORKFLOW_READ_PERMISSIONS)}).data
            _require(self._token is not None, "workflow_minted_token_unusable")
            try:
                self._expires = canonical.parse_ts(minted.get("expires_at")).timestamp()
            except Exception:
                raise WorkflowReadError("workflow_token_expiry_invalid") from None
            _require(self._clock() < self._expires <= self._clock() + 3660, "workflow_token_expiry_invalid")
            _require(minted.get("permissions") == WORKFLOW_READ_PERMISSIONS, "workflow_token_permissions_mismatch")
            _require(minted.get("repository_selection") in {None, "selected"}, "workflow_token_selection_mismatch")
            repositories = minted.get("repositories")
            _require(isinstance(repositories, list) and len(repositories) == 1, "workflow_token_repositories_mismatch")
            self._repository(repositories[0])
            self._repository_data = self._get(self._path())
            self._repository(self._repository_data)
            yield self
        except Exception as error:
            self._failed = True
            self.failure_reason = error.code if isinstance(error, WorkflowReadError) else "workflow_evidence_invalid"
            raise WorkflowReadError(self.failure_reason) from None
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

    def _repository(self, value: Any) -> None:
        t = self.target
        _require(isinstance(value, dict) and type(value.get("id")) is int and value["id"] == t.repository_id
                 and value.get("node_id") == t.repository_node_id and value.get("full_name") == t.repo,
                 "workflow_repository_mismatch")

    def _pull_identity(self, value: dict) -> None:
        t = self.target
        _require(type(value.get("id")) is int and value["id"] == t.pull_id
                 and type(value.get("number")) is int and value["number"] == t.number
                 and value.get("node_id") == t.pull_node_id, "workflow_pull_identity_mismatch")
        for side in ("head", "base"):
            ref = value.get(side)
            _require(isinstance(ref, dict), "workflow_pull_ref_invalid")
            self._repository(ref.get("repo"))

    def _fresh_pull(self, value: dict) -> None:
        self._pull_identity(value)
        t = self.target
        _require(value.get("state") == "open" and value.get("draft") is False and value.get("merged") is False
                 and value["head"].get("ref") == t.head_ref and value["head"].get("sha") == t.head_sha
                 and value["base"].get("ref") == t.base_ref, "workflow_pull_tuple_changed")

    def _base(self) -> str:
        value = self._get(self._ref_path())
        obj = value.get("object")
        _require(value.get("ref") == "refs/heads/" + self.target.base_ref and isinstance(obj, dict)
                 and obj.get("type") == "commit" and _sha(obj.get("sha")), "workflow_base_ref_invalid")
        return obj["sha"]

    def _start_operation(self, purpose: str) -> None:
        _require(self.purpose == purpose and not self._used, "workflow_operation_not_allowed")
        self._used = True

    def _pagination(self, headers: dict, page: int, last: int) -> None:
        links = [value for key, value in headers.items() if key.lower() == "link"]
        _require(len(links) <= 1, "workflow_pagination_duplicate_header")
        relations = {}
        for part in links[0].split(",") if links else []:
            match = re.fullmatch(r'\s*<([^<>]+)>;\s*rel="(next|prev|first|last)"\s*', part)
            _require(match is not None, "workflow_pagination_invalid")
            url, relation = match.groups()
            parsed = urlsplit(url)
            _require(parsed.scheme == "https" and parsed.netloc == "api.github.com"
                     and parsed.path == self._pull_path() + "/commits" and not parsed.fragment,
                     "workflow_pagination_route_mismatch")
            pairs = parse_qsl(parsed.query, keep_blank_values=True)
            query = dict(pairs)
            _require(len(pairs) == len(query) == 2 and query.get("per_page") == "100"
                     and re.fullmatch(r"[1-3]", query.get("page", "")) is not None
                     and relation not in relations, "workflow_pagination_invalid")
            relations[relation] = int(query["page"])
        _require((relations.get("next") == page + 1) if page < last else "next" not in relations,
                 "workflow_pagination_incomplete")
        _require(all(relations.get(name, expected) == expected for name, expected in
                     (("prev", page - 1), ("first", 1), ("last", last))), "workflow_pagination_inconsistent")

    def _commits(self, count: int) -> list[dict]:
        _require(type(count) is int and 0 < count <= 250, "workflow_commit_count_invalid")
        result, seen = [], set()
        last = (count + 99) // 100
        for page in range(1, last + 1):
            response = self._send("GET", self._pull_path() + f"/commits?per_page=100&page={page}", array=True)
            values = response.data
            _require(isinstance(values, list) and len(values) == min(100, count - len(result)),
                     "workflow_commit_collection_incomplete")
            self._pagination(response.headers, page, last)
            for item in values:
                _require(isinstance(item, dict) and _sha(item.get("sha")) and item["sha"] not in seen,
                         "workflow_commit_identity_invalid")
                detail = item.get("commit")
                author = detail.get("author") if isinstance(detail, dict) else None
                _require(isinstance(author, dict) and isinstance(author.get("email"), str) and bool(author["email"])
                         and isinstance(detail.get("message"), str), "workflow_commit_attribution_missing")
                seen.add(item["sha"])
                result.append(item)
        _require(self.target.head_sha in seen, "workflow_reviewed_head_missing")
        return result

    @_evidence
    def preflight(self, *, author_runtime: str | None = None) -> dict:
        self._start_operation("preflight")
        _require(author_runtime is None or author_runtime in {"claude", "codex", "mistral"},
                 "workflow_author_runtime_invalid")
        _require(self._repository_data["default_branch"] == self.target.base_ref, "workflow_default_base_mismatch")
        pull = self._get(self._pull_path())
        self._fresh_pull(pull)
        _require(self._base() == self.target.base_sha, "workflow_base_tuple_changed")
        commits = self._commits(pull.get("commits"))
        try:
            author = select_author(commit_runtimes(commits), self.runtime, author_runtime)
        except Exception:
            raise WorkflowReadError("workflow_author_independence_failed") from None
        final = self._get(self._pull_path())
        self._fresh_pull(final)
        _require(type(final.get("commits")) is int and final["commits"] == len(commits),
                 "workflow_commit_count_changed")
        base = self._base()
        _require(base == self.target.base_sha, "workflow_base_tuple_changed")
        repo = self._get(self._path())
        self._repository(repo)
        _require(repo.get("default_branch") == self.target.base_ref, "workflow_default_base_mismatch")
        return deepcopy({"pull": final, "commits": commits, "author_runtime": author, "live_base": base})

    def _observation_start(self, purpose: str) -> None:
        self._start_operation(purpose)
        self._observation = {"effect": "uncertain", "tuple_current": None,
                             "creator_attribution": "not_established"}

    def _current_tuple(self) -> bool:
        pull = self._get(self._pull_path(), version=GITHUB_EFFECT_READ_API_VERSION
                         if self.purpose == "observe-integration" else None)
        self._pull_identity(pull)
        repo = self._get(self._path())
        self._repository(repo)
        base = self._base()
        t = self.target
        return (pull.get("state") == "open" and pull.get("draft") is False and pull.get("merged") is False
                and pull["head"].get("ref") == t.head_ref and pull["head"].get("sha") == t.head_sha
                and pull["base"].get("ref") == t.base_ref and repo.get("default_branch") == t.base_ref
                and base == t.base_sha)

    def _coordinator_actor(self, value: Any) -> bool:
        c = self._coordinator
        return (isinstance(value, dict) and type(value.get("id")) is int and value["id"] == c.bot_id
                and value.get("node_id") == c.bot_node_id and value.get("login") == c.bot_login
                and value.get("type") == "Bot")

    @_evidence
    def observe_publication(self, *, comment_id: int | None, body_sha256: str) -> dict:
        self._observation_start("observe-publication")
        _require(isinstance(body_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", body_sha256) is not None,
                 "workflow_body_digest_invalid")
        if comment_id is None:
            return self.observation_snapshot
        _require(_positive(comment_id), "workflow_comment_id_invalid")
        self._selected_comment = comment_id
        self._pull_identity(self._get(self._pull_path()))
        value = self._get(self._path(f"/issues/comments/{comment_id}"))
        c = self._coordinator
        app = value.get("performed_via_github_app")
        valid_identity = (type(value.get("id")) is int and value["id"] == comment_id
                          and value.get("url") == GITHUB_API_ORIGIN + self._path(f"/issues/comments/{comment_id}")
                          and value.get("html_url") == f"https://github.com/{self.target.repo}/pull/{self.target.number}#issuecomment-{comment_id}"
                          and value.get("issue_url") == GITHUB_API_ORIGIN + self._path(f"/issues/{self.target.number}")
                          and self._coordinator_actor(value.get("user")) and isinstance(app, dict)
                          and type(app.get("id")) is int and app["id"] == c.app_id
                          and app.get("node_id") == c.node_id and app.get("slug") == c.slug)
        if not valid_identity:
            self._observation["effect"] = "not_confirmed"
        else:
            self._observation.update(comment_id=comment_id, comment_url=value["html_url"])
            body = value.get("body")
            valid_body = False
            try:
                _require(isinstance(body, str) and len(body.encode("utf-8")) <= 48_000
                         and hashlib.sha256(body.encode("utf-8")).hexdigest() == body_sha256,
                         "workflow_comment_body_mismatch")
                lines = canonical._verdict_lines(body)
                _require(len(lines) == 1, "workflow_comment_verdict_invalid")
                verdict = canonical._verdict_fields(lines[0])
                t = self.target
                _require(verdict["work_object"] == self.work_object and verdict["head_sha"] == t.head_sha
                         and verdict["base_ref_name"] == t.base_ref and verdict["base_sha"] == t.base_sha
                         and verdict["reviewer_runtime"] == self.runtime,
                         "workflow_comment_tuple_mismatch")
                verdict.update(durable_ref=value["html_url"], durable_ts=value.get("created_at"))
                canonical.verify_durable_verdict(verdict, reader=_ExactCarrier(value))
                valid_body = True
            except Exception:
                pass  # Observed mismatched evidence is not a confirmation; never echo raw content.
            self._observation.update(effect="confirmed" if valid_body else "not_confirmed", body_sha256=body_sha256)
        self._observation["tuple_current"] = self._current_tuple()
        return self.observation_snapshot

    def _merge_matches(self, pull: dict, merge_sha: str) -> bool:
        """Reuse the writer's pure historical predicates, without its transport."""
        self._pull_identity(pull)  # Also bind the numeric PR id and both repository full names.
        t, c = self.target, self._coordinator
        expected = OperatorCommentTarget(
            owner=t.owner, repository=t.repository, repository_id=t.repository_id,
            repository_node_id=t.repository_node_id, pr_number=t.number,
            pr_node_id=t.pull_node_id, head_ref=t.head_ref, head_sha=t.head_sha,
            base_ref=t.base_ref, base_sha=t.base_sha, app_id=c.app_id,
            app_node_id=c.node_id, app_slug=c.slug, installation_id=c.installation_id,
            bot_id=c.bot_id, bot_node_id=c.bot_node_id,
        )
        try:
            require_pull_integration_effect(expected, merge_sha, pull)
        except GitHubError:
            return False
        return True

    @_evidence
    def observe_integration(self, *, gate_base: str, expected_merge_sha: str | None = None) -> dict:
        self._observation_start("observe-integration")
        _require(_sha(gate_base) and (expected_merge_sha is None or _sha(expected_merge_sha)),
                 "workflow_merge_expectation_invalid")
        pull = self._get(self._pull_path(), version=GITHUB_EFFECT_READ_API_VERSION)
        self._pull_identity(pull)
        merge = pull.get("merge_commit_sha")
        if (not _sha(merge) or not self._merge_matches(pull, merge)
                or (expected_merge_sha is not None and merge != expected_merge_sha)):
            self._observation["effect"] = "not_confirmed"
        else:
            self._observation["merge_sha"] = merge
            self._selected_merge = merge  # Only the bound PR selects this one route.
            commit = self._get(self._path(f"/git/commits/{merge}"))
            parents = commit.get("parents")
            observed = [p.get("sha") for p in parents if isinstance(p, dict)] if isinstance(parents, list) else []
            valid_parents = (isinstance(parents, list) and len(parents) == len(observed) == 2
                             and all(_sha(value) for value in observed))
            matched = (commit.get("sha") == merge and valid_parents
                       and observed == [gate_base, self.target.head_sha])
            reread = self._get(self._pull_path(), version=GITHUB_EFFECT_READ_API_VERSION)
            matched = self._merge_matches(reread, merge) and matched
            self._observation["effect"] = "confirmed" if matched else "not_confirmed"
            if valid_parents:
                self._observation["parents"] = observed
        self._observation["tuple_current"] = self._current_tuple()
        return self.observation_snapshot
