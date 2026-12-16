"""Synthetic HTTP acceptance through real App signing and the canonical gate."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from urllib.parse import urlsplit, parse_qs

import pytest

from agentic_task import comms_protocol as cp
from agentic_task.github_app import HTTPResponse
from agentic_task.review_gate_reader import (
    AppIdentity,
    ReviewTarget,
    VerifiedGateReader,
    READ_PERMISSIONS,
    Q01,
    Q02,
)

HEAD, BASE, LIVE, MERGE = "1" * 40, "2" * 40, "3" * 40, "4" * 40
NOW = 1791504000.0
REPO = "fixture/repository"
WO = REPO + "#7"
STAMP = datetime.fromtimestamp(NOW - 30, timezone.utc).isoformat().replace("+00:00", "Z")
PREFIX = "/repos/" + REPO


def comment(
    identifier=10, *, decision="PASS", base=BASE, author="multi-agentic-coordinator[bot]", body=None
):
    return {
        "id": identifier,
        "html_url": f"https://github.com/{REPO}/pull/7#issuecomment-{identifier}",
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/7",
        "user": {"login": author, "type": "Bot"},
        "created_at": STAMP,
        "updated_at": STAMP,
        "body": body
        if body is not None
        else f"VERDICT {decision} {WO} head={HEAD} baseRefName=main base={base} reviewer=codex author=claude",
        "performed_via_github_app": {"id": 100},
    }


def check(
    identifier="check-1",
    *,
    name="test",
    conclusion="SUCCESS",
    started=STAMP,
    suite="suite-1",
):
    return {
        "__typename": "CheckRun",
        "id": identifier,
        "name": name,
        "status": "COMPLETED",
        "conclusion": conclusion,
        "startedAt": started,
        "checkSuite": {"id": suite},
    }


@pytest.fixture(scope="module")
def pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


class SyntheticGitHub:
    """Strict fixed-operation peer; it never manufactures a gate snapshot."""

    def __init__(self, pem):
        self.pem = pem
        self.calls = []
        self.closed = False
        self.clock = NOW
        self.monotonic = 100.0
        self.comment_phase = 0
        self.app_phase = 0
        self.live = BASE
        self.mutate = lambda method, path, body, data, headers: None
        self.histories = [[comment()], [comment()], [comment()]]
        self.rollup_pages = [[check()]]
        self.rules_pages = [[]]
        self.run_pages = [
            [
                {
                    "id": 1,
                    "name": "test",
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"id": 99},
                }
            ]
        ]
        self.files_pages = [[{"filename": "candidate.py"}]]
        self.suite_count = 1
        self.required = [{"context": "test", "app_id": 99}]
        self.classic = True
        self.repository = {
            "id": 101,
            "node_id": "repo-node",
            "full_name": REPO,
            "default_branch": "main",
        }
        self.pull = {
            "id": 202,
            "node_id": "pull-node",
            "number": 7,
            "state": "open",
            "draft": False,
            "merged": False,
            "head": {"sha": HEAD, "ref": "feature", "repo": {"id": 101, "node_id": "repo-node"}},
            "base": {"ref": "main", "repo": {"id": 101, "node_id": "repo-node"}},
            "merge_commit_sha": MERGE,
        }
        self.view = {
            "id": "pull-node",
            "number": 7,
            "state": "OPEN",
            "isDraft": False,
            "headRefName": "feature",
            "headRefOid": HEAD,
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "reviewDecision": None,
        }
        self.comparison = {
            "status": "ahead",
            "total_commits": 1,
            "commits": [{"sha": LIVE}],
            "files": [{"filename": "other.py"}],
        }
        self.parents = [LIVE, HEAD]
        self.reader = VerifiedGateReader(
            ReviewTarget(
                "fixture", "repository", 101, "repo-node", 7, 202, "pull-node", HEAD, "main"
            ),
            reviewer=AppIdentity(11, "reviewer-node", cp.RUNTIME_APP_SLUGS["codex"], pem),
            runtime="codex",
            read_app=AppIdentity(12, "read-node", "reader-app", pem),
            installation_id=13,
            sender=self,
            clock=lambda: self.clock,
            monotonic=lambda: self.monotonic,
        )

    def close(self):
        self.closed = True

    def __call__(self, method, url, headers, raw, timeout, limit):
        import jwt
        from cryptography.hazmat.primitives import serialization

        assert url.startswith("https://api.github.com/") and timeout <= 15 and limit == 1048576
        parsed = urlsplit(url)
        path, query = parsed.path, parse_qs(parsed.query)
        body = json.loads(raw) if raw is not None else None
        assert headers["X-GitHub-Api-Version"] == (
            "2022-11-28"
            if path == PREFIX + "/pulls/7"
            and self.reader._selected is not None
            and self.reader._live != BASE
            and self.reader._allowed_merge is None
            else "2026-03-10"
        )
        auth = headers["Authorization"]
        if path.startswith("/app"):
            decoded = jwt.decode(
                auth.removeprefix("Bearer "),
                serialization.load_pem_private_key(self.pem, None).public_key(),
                algorithms=["RS256"],
                options={"verify_exp": False, "verify_iat": False},
            )
            assert decoded["iss"] in {"11", "12"} and decoded["exp"] - decoded["iat"] == 360
        else:
            assert auth == "Bearer synthetic-fixture-token"
        self.calls.append((method, path, deepcopy(query), deepcopy(body)))
        response_headers = {}
        status = 200
        if path == "/app":
            self.app_phase += 1
            data = (
                {"id": 11, "node_id": "reviewer-node", "slug": cp.RUNTIME_APP_SLUGS["codex"]}
                if self.app_phase == 1
                else {"id": 12, "node_id": "read-node", "slug": "reader-app"}
            )
        elif path == "/app/installations/13":
            data = {"id": 13, "app_id": 12, "app_slug": "reader-app", "suspended_at": None}
        elif path == "/app/installations/13/access_tokens":
            assert method == "POST" and body == {
                "repository_ids": [101],
                "permissions": READ_PERMISSIONS,
            }
            data = {
                "token": "synthetic-fixture-token",
                "expires_at": datetime.fromtimestamp(NOW + 3600, timezone.utc).isoformat(),
                "permissions": dict(READ_PERMISSIONS),
                "repositories": [deepcopy(self.repository)],
            }
        elif path == "/installation/token":
            assert method == "DELETE" and body is None
            status, data = 204, None
        elif path == "/graphql":
            assert method == "POST" and set(body) == {"query", "operationName", "variables"}
            if body["operationName"] == "VerifiedGatePull":
                assert body == {
                    "operationName": "VerifiedGatePull",
                    "query": Q01,
                    "variables": {"owner": "fixture", "name": "repository", "number": 7},
                }
                data = {
                    "data": {
                        "repository": {
                            "id": "repo-node",
                            "nameWithOwner": REPO,
                            "pullRequest": deepcopy(self.view),
                        }
                    }
                }
            else:
                assert body["operationName"] == "VerifiedGateChecks" and body["query"] == Q02
                assert (
                    set(body["variables"]) == {"id", "after"}
                    and body["variables"]["id"] == "pull-node"
                )
                cursor = body["variables"]["after"]
                page = int(cursor.removeprefix("cursor-")) if cursor else 0
                items = self.rollup_pages[page]
                info = {
                    "hasNextPage": page + 1 < len(self.rollup_pages),
                    "endCursor": f"cursor-{page + 1}",
                }
                data = {
                    "data": {
                        "node": {
                            "__typename": "PullRequest",
                            "id": "pull-node",
                            "number": 7,
                            "repository": {"id": "repo-node", "nameWithOwner": REPO},
                            "headRefOid": HEAD,
                            "baseRefName": "main",
                            "commits": {
                                "nodes": [
                                    {
                                        "commit": {
                                            "oid": HEAD,
                                            "statusCheckRollup": {
                                                "contexts": {
                                                    "totalCount": sum(map(len, self.rollup_pages)),
                                                    "pageInfo": info,
                                                    "nodes": deepcopy(items),
                                                }
                                            },
                                        }
                                    }
                                ]
                            },
                        }
                    }
                }
        elif path == PREFIX:
            data = deepcopy(self.repository)
        elif path == PREFIX + "/pulls/7":
            data = deepcopy(self.pull)
        elif path == PREFIX + "/branches/main":
            data = {
                "name": "main",
                "commit": {"sha": self.live},
                "protected": True,
                "protection": {"enabled": self.classic},
            }
        elif path == PREFIX + "/branches/main/protection":
            data = {"required_status_checks": {"checks": deepcopy(self.required)}}
        elif path == PREFIX + "/git/ref/heads/main":
            data = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.live}}
        elif "/compare/" in path:
            assert path == PREFIX + f"/compare/{BASE}...{LIVE}" and query == {
                "per_page": ["100"],
                "page": ["1"],
            }
            data = deepcopy(self.comparison)
        elif path == PREFIX + "/git/commits/" + MERGE:
            data = {"sha": MERGE, "parents": [{"sha": s} for s in self.parents]}
        elif path in (PREFIX + "/git/commits/" + BASE, PREFIX + "/git/commits/" + LIVE):
            # The protected base as git objects, for the gate's roster read: a
            # tree without .agents/, i.e. a repository with no people roster.
            # In-process tests never reach this (tests/conftest.py stands in
            # for the read); the packaged subprocess does.
            data = {"sha": path.rsplit("/", 1)[1], "tree": {"sha": "5" * 40}}
        elif path == PREFIX + "/git/trees/" + "5" * 40:
            data = {"sha": "5" * 40, "truncated": False, "tree": [
                {"path": "README.md", "mode": "100644", "type": "blob", "sha": "6" * 40, "size": 2},
            ]}
        elif path.startswith(PREFIX + "/issues/comments/"):
            identifier = int(path.rsplit("/", 1)[1])
            history = self.histories[0]
            flattened = (
                [c for page in history for c in page]
                if history and isinstance(history[0], list)
                else history
            )
            data = deepcopy(next(c for c in flattened if c["id"] == identifier))
        elif path.endswith("/check-suites"):
            sha = path.split("/")[-2]
            assert sha in {HEAD, MERGE} and query == {"per_page": ["1"], "page": ["1"]}
            data = {
                "total_count": self.suite_count,
                "check_suites": [{"id": 1, "head_sha": sha}] if self.suite_count else [],
            }
        else:
            assert method == "GET" and query["per_page"] == ["100"]
            page = int(query["page"][0])
            if path == PREFIX + "/issues/7/comments":
                if page == 1:
                    self.comment_phase += 1
                history = self.histories[self.comment_phase - 1]
                pages = history if history and isinstance(history[0], list) else [history]
            elif path == PREFIX + "/rules/branches/main":
                pages = self.rules_pages
            elif path.endswith("/check-runs"):
                assert path.split("/")[-2] in {HEAD, MERGE}
                pages = self.run_pages
            elif path == PREFIX + "/pulls/7/files":
                pages = self.files_pages
            else:
                raise AssertionError("unsupported synthetic route: " + path)
            data = deepcopy(pages[page - 1])
            if path.endswith("/check-runs"):
                data = {"total_count": sum(map(len, pages)), "check_runs": data}
            if page < len(pages):
                response_headers["Link"] = (
                    f'<https://api.github.com{path}?per_page=100&page={page + 1}>; rel="next"'
                )
        self.mutate(method, path, body, data, response_headers)
        encoded = b"" if status == 204 else json.dumps(data).encode()
        return HTTPResponse(status, response_headers, encoded, url)

    def evaluate(self):
        return cp.merge_gate_reading(
            None, None, datetime.fromtimestamp(self.clock, timezone.utc), reader=self.reader
        )


@pytest.fixture
def github(pem, monkeypatch):
    def forbid(*args, **kwargs):
        raise AssertionError("reader reached a legacy credential/gh path")

    monkeypatch.setattr(cp, "_gh_json", forbid)
    monkeypatch.setattr(cp, "authenticate_runtime", forbid)
    return SyntheticGitHub(pem)


def assert_cleanup(github):
    assert sum(m == "POST" and p.endswith("/access_tokens") for m, p, _, _ in github.calls) == 1
    assert sum(m == "DELETE" and p == "/installation/token" for m, p, _, _ in github.calls) == 1
    assert github.closed and github.reader.cleanup_status == "completed"


def test_real_reader_canonical_gate_and_three_fresh_comment_phases(github):
    allowed, failures, snapshot = github.evaluate()
    assert allowed, failures
    assert github.comment_phase == 3 and snapshot["checks"] == [{"name": "test", "bucket": "pass"}]
    assert snapshot["read_at"] == datetime.fromtimestamp(NOW, timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )
    assert_cleanup(github)
    assert github.reader._token is None
    assert not github.evaluate()[0]


@pytest.mark.parametrize("phase", [1, 2])
def test_fresh_later_block_not_hidden_by_discovery_cache(github, phase):
    github.histories[phase].append(comment(11, decision="BLOCK"))
    allowed, failures, snapshot = github.evaluate()
    # Gate replay sees only gate declarations; later BLOCKs must be present in
    # the later primary read. A BLOCK seen only in replay is not fabricated.
    assert allowed is (phase == 1)
    if phase == 2:
        assert snapshot["later_blocks"] == 1 and "review-decision" in failures
    assert_cleanup(github)


@pytest.mark.parametrize(
    "kind",
    [
        "carrier-edit",
        "carrier-body",
        "carrier-id",
        "carrier-url",
        "carrier-issue",
        "carrier-author",
        "hidden-block",
    ],
)
def test_selected_carrier_is_reauthenticated_without_fallback(github, kind):
    def mutate(method, path, body, data, headers):
        if path == PREFIX + "/issues/comments/10":
            if kind == "carrier-edit":
                data["updated_at"] = "2026-10-09T01:00:00Z"
            if kind == "carrier-body":
                data["body"] += " changed"
            if kind == "carrier-id":
                data["id"] = 9
            if kind == "carrier-url":
                data["html_url"] += "x"
            if kind == "carrier-issue":
                data["issue_url"] += "0"
            if kind == "carrier-author":
                data["user"]["login"] = "attacker"
            if kind == "hidden-block":
                data["body"] += "\n<!-- " + comment(decision="BLOCK")["body"] + " -->"

    github.mutate = mutate
    assert not github.evaluate()[0]
    assert_cleanup(github)


@pytest.mark.parametrize(
    "kind",
    [
        "wrong-app-id",
        "bool-app-id",
        "wrong-node",
        "wrong-slug",
        "wrong-installation",
        "suspended",
        "missing-suspended",
    ],
)
def test_real_app_and_installation_identity_refusals(github, kind):
    def mutate(method, path, body, data, headers):
        if path == "/app" and github.app_phase == 1:
            if kind == "wrong-app-id":
                data["id"] = 22
            if kind == "bool-app-id":
                data["id"] = True
            if kind == "wrong-node":
                data["node_id"] = "foreign"
            if kind == "wrong-slug":
                data["slug"] = cp.RUNTIME_APP_SLUGS["claude"]
        if path == "/app/installations/13":
            if kind == "wrong-installation":
                data["id"] = 14
            if kind == "suspended":
                data["suspended_at"] = STAMP
            if kind == "missing-suspended":
                del data["suspended_at"]

    github.mutate = mutate
    assert not github.evaluate()[0]
    assert not any(m == "POST" for m, _, _, _ in github.calls)
    assert github.closed


@pytest.mark.parametrize(
    "kind", ["grant", "repo-count", "repo-id", "expiry", "missing-token", "lost-mint"]
)
def test_one_shot_mint_validation_and_cleanup(github, kind):
    def mutate(method, path, body, data, headers):
        if path.endswith("/access_tokens"):
            if kind == "grant":
                data["permissions"]["actions"] = "read"
            if kind == "repo-count":
                data["repositories"].append(data["repositories"][0])
            if kind == "repo-id":
                data["repositories"][0]["id"] = 42
            if kind == "expiry":
                data["expires_at"] = STAMP
            if kind == "missing-token":
                del data["token"]
            if kind == "lost-mint":
                raise TimeoutError("synthetic lost response")

    github.mutate = mutate
    assert not github.evaluate()[0]
    if kind in {"missing-token", "lost-mint"}:
        assert github.reader.cleanup_status == "uncertain"
        assert not any(m == "DELETE" for m, _, _, _ in github.calls)
    else:
        assert_cleanup(github)


@pytest.mark.parametrize(
    "kind",
    [
        "nondefault",
        "unprotected",
        "fork",
        "deleted-fork",
        "missing-id",
        "wrong-pr",
        "draft",
        "closed",
        "merged",
        "wrong-head",
        "wrong-base",
    ],
)
def test_admitted_target_restrictions(github, kind):
    if kind == "nondefault":
        github.repository["default_branch"] = "other"
    if kind == "fork":
        github.pull["head"]["repo"]["id"] = 99
    if kind == "deleted-fork":
        github.pull["head"]["repo"] = None
    if kind == "missing-id":
        del github.pull["base"]["repo"]["node_id"]
    if kind == "wrong-pr":
        github.pull["id"] = 303
    if kind == "draft":
        github.pull["draft"] = True
    if kind == "closed":
        github.pull["state"] = "closed"
    if kind == "merged":
        github.pull["merged"] = True
    if kind == "wrong-head":
        github.pull["head"]["sha"] = LIVE
    if kind == "wrong-base":
        github.pull["base"]["ref"] = "release"
    if kind == "unprotected":
        github.mutate = lambda m, p, b, d, h: (
            d.update(protected=False) if p.endswith("/branches/main") else None
        )
    assert not github.evaluate()[0]
    assert_cleanup(github)


@pytest.mark.parametrize(
    "rule",
    ["workflows", "code_scanning", "required_deployments", "merge_queue", "new_unknown", None],
)
def test_unknown_policy_cannot_shrink_contract(github, rule):
    github.rules_pages = [[], [{"type": rule}]]
    # A valid nonempty first page ensures the unknown rule is read on page two.
    github.rules_pages[0] = [{"type": "required_signatures"}]
    assert not github.evaluate()[0]
    assert_cleanup(github)


def test_rulesets_only_policy_union_and_empty_contract(github):
    github.classic = False
    github.rules_pages = [
        [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "test", "integration_id": 99}]
                },
            }
        ]
    ]
    assert github.evaluate()[0]
    assert not any(p.endswith("/protection") for _, p, _, _ in github.calls)
    assert_cleanup(github)


@pytest.mark.parametrize("producer", [98, None, True, "99"])
def test_page_two_producer_cannot_disappear_behind_rollup_winner(github, producer):
    run = deepcopy(github.run_pages[0][0])
    run.update(id=2, app={"id": producer})
    github.run_pages.append([run])
    allowed, failures, _ = github.evaluate()
    assert not allowed and "ci-terminal-green" in failures
    assert_cleanup(github)


@pytest.mark.parametrize(
    "value,allowed",
    [
        (None, True),
        ("APPROVED", True),
        ("REVIEW_REQUIRED", False),
        ("CHANGES_REQUESTED", False),
        ("UNKNOWN_ENUM", False),
    ],
)
def test_nullable_review_decision(github, value, allowed):
    github.view["reviewDecision"] = value
    assert github.evaluate()[0] is allowed
    assert_cleanup(github)


@pytest.mark.parametrize("carry_forward", [False, True])
@pytest.mark.parametrize(
    "field,value,failure",
    [
        ("mergeable", "CONFLICTING", "mergeable"),
        ("mergeable", "UNKNOWN", "mergeable"),
        ("reviewDecision", "CHANGES_REQUESTED", "review-decision"),
        ("reviewDecision", "REVIEW_REQUIRED", "review-decision"),
        ("reviewDecision", None, None),
        ("reviewDecision", "APPROVED", None),
    ],
)
def test_canonical_evaluator_scores_final_pull_observation(github, carry_forward, field, value, failure):
    github.view["reviewDecision"] = "APPROVED"
    if carry_forward:
        github.live = LIVE
    observations = []

    def mutate(method, path, body, data, headers):
        if path == "/graphql" and body["operationName"] == "VerifiedGatePull":
            pull = data["data"]["repository"]["pullRequest"]
            if observations:
                pull[field] = value
            observations.append(deepcopy(pull))

    github.mutate = mutate
    allowed, failures, snapshot = github.evaluate()
    assert len(observations) == 2
    assert observations[0]["mergeable"] == "MERGEABLE"
    assert observations[0]["reviewDecision"] == "APPROVED"
    assert observations[1][field] == value
    assert allowed is (failure is None), failures
    assert failures == ([] if failure is None else [failure])
    assert snapshot["mergeable"] == observations[1]["mergeable"]
    assert snapshot["review_decision"] == (observations[1]["reviewDecision"] or "")
    assert snapshot["head_sha"] == HEAD
    assert snapshot["base_sha"] == (LIVE if carry_forward else BASE)
    assert_cleanup(github)


def test_repeated_raw_link_headers_cannot_hide_rules_from_canonical_reader(github):
    from agentic_task.github_app import BoundedGitHubSender
    from tests.test_http_deadlines import server

    rules_path = PREFIX + "/rules/branches/main"
    with server() as (httpd, url):
        httpd.repeated_headers = [
            ("Link", f'<https://api.github.com{rules_path}?per_page=100&page=2>; rel="next"'),
            ("Link", f'<https://api.github.com{rules_path}?per_page=100&page=1>; rel="last"'),
        ]
        transport = BoundedGitHubSender(inherit_network_environment=False)

        class WireRules:
            def __call__(self, method, target_url, headers, body, timeout, limit):
                response = github(method, target_url, headers, body, timeout, limit)
                if urlsplit(target_url).path == rules_path:
                    response = transport(method, url + "/repeated-links/200", headers, body, timeout, limit)
                    return HTTPResponse(response.status, response.headers, response.body, target_url)
                return response

            def close(self):
                transport.close()
                github.close()

        github.reader._sender = WireRules()
        allowed, failures, snapshot = github.evaluate()
        assert not allowed, failures
        assert snapshot is None
        assert github.reader.read_at is None
        assert httpd.requests == ["/repeated-links/200"]
        assert transport._transport._state.process is None
        assert_cleanup(github)


@pytest.mark.parametrize(
    "kind",
    ["next-after-last", "last-shrank", "last-grew", "missing-next", "next-past-current-last", "next-past-remembered-last"],
)
def test_conflicting_pagination_cannot_truncate_or_change_a_rules_collection(github, kind):
    path = PREFIX + "/rules/branches/main"
    github.rules_pages = [[{"type": "required_signatures"}] for _ in range(3)]
    if kind in {"last-shrank", "missing-next"}:
        github.rules_pages[2] = [{"type": "workflows"}]
    requested = []

    def link(page, relation):
        return f'<https://api.github.com{path}?per_page=100&page={page}>; rel="{relation}"'

    def mutate(method, request_path, body, data, headers):
        if request_path != path:
            return
        page = int(github.calls[-1][2]["page"][0])
        requested.append(page)
        if page == 1:
            last = 1 if kind == "next-after-last" else 2 if kind == "next-past-remembered-last" else 3
            headers["Link"] += ", " + link(last, "last")
        elif page == 2:
            if kind == "last-shrank":
                headers["Link"] = link(2, "last")
            elif kind == "last-grew":
                headers["Link"] += ", " + link(4, "last")
            elif kind == "missing-next":
                headers.pop("Link")
            elif kind == "next-past-current-last":
                headers["Link"] += ", " + link(2, "last")

    github.mutate = mutate
    allowed, failures, snapshot = github.evaluate()
    assert not allowed, failures
    assert snapshot is None
    assert github.reader.read_at is None
    assert requested == ([1] if kind == "next-after-last" else [1, 2])
    assert_cleanup(github)


@pytest.mark.parametrize("last_mode", ["every-page", "first-only", "introduced-later", "absent"])
def test_consistent_last_page_metadata_preserves_complete_collections(github, last_mode):
    path = PREFIX + "/rules/branches/main"
    github.rules_pages = [[{"type": "required_signatures"}] for _ in range(3)]
    requested = []

    def mutate(method, request_path, body, data, headers):
        if request_path != path:
            return
        page = int(github.calls[-1][2]["page"][0])
        requested.append(page)
        if last_mode == "every-page" or (last_mode == "first-only" and page == 1) or (last_mode == "introduced-later" and page == 2):
            last = f'<https://api.github.com{path}?per_page=100&page=3>; rel="last"'
            headers["Link"] = headers["Link"] + ", " + last if "Link" in headers else last

    github.mutate = mutate
    allowed, failures, snapshot = github.evaluate()
    assert allowed, failures
    assert snapshot is not None and requested == [1, 2, 3]
    assert_cleanup(github)


@pytest.mark.parametrize("ci_passes", [True, False])
def test_selected_verdict_is_detached_completed_evidence_not_gate_authority(github, ci_passes):
    with pytest.raises(cp.ProtocolError, match="selected verdict evidence unavailable"):
        _ = github.reader.selected_verdict
    github.rollup_pages[0][0]["conclusion"] = "SUCCESS" if ci_passes else "FAILURE"
    allowed, failures, snapshot = github.evaluate()
    assert allowed is ci_passes
    assert failures == ([] if ci_passes else ["ci-terminal-green"])
    assert snapshot is not None
    selected = github.reader.selected_verdict
    assert selected == github.reader._selected
    assert selected["work_object"] == WO
    assert selected["durable_ref"] == comment()["html_url"]
    assert selected["head_sha"] == HEAD and selected["base_sha"] == BASE
    assert selected["reviewer_runtime"] == "codex" and selected["author_runtime"] == "claude"
    selected["durable_ref"] = "changed locally"
    assert github.reader.selected_verdict["durable_ref"] == comment()["html_url"]
    assert_cleanup(github)


@pytest.mark.parametrize("failure", ["incomplete", "cleanup"])
def test_selected_verdict_unavailable_after_incomplete_or_unclean_run(github, failure):
    def mutate(method, path, body, data, headers):
        if failure == "incomplete" and path == PREFIX + "/issues/comments/10":
            data["body"] = "edited carrier"
        if failure == "cleanup" and method == "DELETE":
            raise OSError("synthetic lost cleanup response")

    github.mutate = mutate
    assert not github.evaluate()[0]
    assert github.reader._selected is not None
    with pytest.raises(cp.ProtocolError, match="selected verdict evidence unavailable"):
        _ = github.reader.selected_verdict
    if failure == "incomplete":
        assert github.reader.read_at is None
        assert_cleanup(github)
    else:
        assert github.reader.cleanup_status == "failed"


@pytest.mark.parametrize("value", [999, 1000, 1001, -1, True, None])
def test_suite_cap(github, value):
    github.suite_count = value
    assert github.evaluate()[0] is (value == 999)
    assert_cleanup(github)


@pytest.mark.parametrize("total", [1, 100, 101, 249, 250])
def test_documented_compare_bound(github, total):
    github.live = LIVE
    github.comparison["total_commits"] = total
    github.comparison["commits"] = [{"sha": f"{i + 100:040x}"} for i in range(total - 1)] + [
        {"sha": LIVE}
    ]
    assert github.evaluate()[0] is (total <= 100)
    assert_cleanup(github)


@pytest.mark.parametrize(
    "kind",
    [
        "parents-reversed",
        "wrong-parent",
        "overlap",
        "rename-overlap",
        "truncated",
        "files-cap",
        "empty-files",
        "merge-failed",
        "merge-producer",
        "middle-block",
    ],
)
def test_carry_forward_preserves_whole_span_paths_parents_and_ci(github, kind):
    github.live = LIVE
    if kind == "parents-reversed":
        github.parents.reverse()
    if kind == "wrong-parent":
        github.parents[0] = BASE
    if kind == "overlap":
        github.comparison["files"] = [{"filename": "candidate.py"}]
    if kind == "rename-overlap":
        github.comparison["files"] = [{"filename": "other.py", "previous_filename": "candidate.py"}]
    if kind == "truncated":
        github.comparison["total_commits"] = 2
    if kind == "files-cap":
        github.comparison["files"] = [{"filename": str(n)} for n in range(300)]
    if kind == "empty-files":
        github.files_pages = [[]]
    if kind == "middle-block":
        middle = "5" * 40
        github.comparison.update(total_commits=2, commits=[{"sha": middle}, {"sha": LIVE}])
        github.histories[2].append(comment(11, decision="BLOCK", base=middle))
    if kind in {"merge-failed", "merge-producer"}:

        def mutate(m, p, b, d, h):
            if p == PREFIX + f"/commits/{MERGE}/check-runs":
                d["check_runs"][0].update(
                    conclusion="failure" if kind == "merge-failed" else "success",
                    app={"id": 98 if kind == "merge-producer" else 99},
                )

        github.mutate = mutate
    assert not github.evaluate()[0]
    assert_cleanup(github)


@pytest.mark.parametrize(
    "kind", ["foreign-id", "foreign-origin", "suffix", "extra-filter", "loop", "duplicate"]
)
def test_untrusted_link_refusal(github, kind):
    github.rules_pages = [[{"type": "required_signatures"}], []]

    def mutate(m, p, b, d, h):
        if p == PREFIX + "/rules/branches/main" and h:
            link = h["Link"]
            if kind == "foreign-id":
                link = link.replace(PREFIX, "/repositories/999")
            if kind == "foreign-origin":
                link = link.replace("api.github.com", "foreign.invalid")
            if kind == "suffix":
                link = link.replace("/rules/branches/main", "/issues/7/comments")
            if kind == "extra-filter":
                link = link.replace("page=2>", "page=2&since=now>")
            if kind == "loop":
                link = link.replace("page=2>", "page=1>")
            if kind == "duplicate":
                link += ", " + link
            h["Link"] = link

    github.mutate = mutate
    assert not github.evaluate()[0]
    assert_cleanup(github)


def test_numeric_repository_alias_is_only_metadata(github):
    github.rules_pages = [[{"type": "required_signatures"}], []]

    def mutate(m, p, b, d, h):
        if "Link" in h:
            h["Link"] = h["Link"].replace(PREFIX, "/repositories/101")

    github.mutate = mutate
    assert github.evaluate()[0]
    assert all(not p.startswith("/repositories/") for _, p, _, _ in github.calls)
    assert_cleanup(github)


@pytest.mark.parametrize(
    "conclusion,bucket",
    [
        ("SUCCESS", "pass"),
        ("SKIPPED", "skipping"),
        ("NEUTRAL", "skipping"),
        ("FAILURE", "fail"),
        ("TIMED_OUT", "fail"),
        ("ACTION_REQUIRED", "fail"),
        ("CANCELLED", "cancel"),
        ("STALE", "pending"),
        ("STARTUP_FAILURE", "pending"),
        (None, "pending"),
    ],
)
def test_cli_check_buckets_are_scored_by_canonical_gate(github, conclusion, bucket):
    github.rollup_pages = [[check(conclusion=conclusion)]]
    allowed, _, snapshot = github.evaluate()
    assert snapshot["checks"] == [{"name": "test", "bucket": bucket}]
    assert allowed is (bucket == "pass")
    assert_cleanup(github)


SUITE_IDENTITY = "verified-reader: check suite identity unavailable"


@pytest.mark.parametrize(
    "kind,allowed,observed,reason",
    [
        ("new-success", True, 1, None),
        ("new-cancel", False, 1, None),
        ("other-suite", False, 2, None),
        ("other-suite-pass", True, 2, None),
        ("sibling-jobs", True, 2, None),
        ("ambiguous-time", False, None, "verified-reader: ambiguous equal-time check winner"),
        ("null-suite", False, None, SUITE_IDENTITY),
        ("missing-suite-id", False, None, SUITE_IDENTITY),
        ("empty-suite-id", False, None, SUITE_IDENTITY),
        ("status-separate", False, 2, None),
    ],
)
def test_graphql_all_pages_then_cli_deduplication(github, kind, allowed, observed, reason):
    # A rerun attempt stays in its run's check suite; a new run gets a new suite.
    # Reader refusals start from an otherwise passing pair, so only the guard can refuse.
    old = check("old", conclusion="CANCELLED")
    new = check("new", started=datetime.fromtimestamp(NOW - 1, timezone.utc).isoformat())
    if reason is not None:
        old["conclusion"] = "SUCCESS"
    if kind == "new-cancel":
        old["conclusion"], new["conclusion"] = "SUCCESS", "CANCELLED"
    if kind == "other-suite":
        new["checkSuite"]["id"] = "suite-2"
    if kind == "other-suite-pass":
        old["conclusion"], new["checkSuite"]["id"] = "SUCCESS", "suite-2"
    if kind == "sibling-jobs":
        old.update(name="lint", conclusion="SUCCESS")
    if kind == "ambiguous-time":
        new.update(startedAt=old["startedAt"], conclusion="CANCELLED")
    if kind == "null-suite":
        new["checkSuite"] = None
    if kind == "missing-suite-id":
        del new["checkSuite"]["id"]
    if kind == "empty-suite-id":
        new["checkSuite"]["id"] = ""
    if kind == "status-separate":
        old = {
            "__typename": "StatusContext",
            "id": "status",
            "context": "test",
            "state": "FAILURE",
            "createdAt": STAMP,
        }
    github.rollup_pages = [[old], [new]]
    result, _, snapshot = github.evaluate()
    assert result is allowed
    assert github.reader.failure_reason == reason
    if observed is not None:
        assert len(snapshot["checks"]) == observed
    assert_cleanup(github)


@pytest.mark.parametrize("kind", ["newest-valid", "newest-edited", "untrusted-newest"])
def test_pass_discovery_highest_immutable_id_never_falls_back(github, kind):
    newer = comment(20)
    if kind == "newest-edited":
        newer["updated_at"] = "2026-10-09T01:00:00Z"
    if kind == "untrusted-newest":
        newer["user"]["login"] = "attacker"
    github.histories[0] = [[comment()], [newer]]
    allowed, _, _ = github.evaluate()
    assert allowed is (kind != "newest-edited")
    carrier_paths = [p for _, p, _, _ in github.calls if "/issues/comments/" in p]
    assert carrier_paths == [
        PREFIX + "/issues/comments/" + ("10" if kind == "untrusted-newest" else "20")
    ]
    assert_cleanup(github)


@pytest.mark.parametrize(
    "kind",
    [
        "open",
        "own-clear",
        "foreign-clear",
        "redeclaration",
        "edited-trusted",
        "edited-untrusted",
        "hidden-gate",
    ],
)
def test_fresh_gate_replay_preserves_declarer_ownership_and_generations(github, kind):
    declared = comment(
        11, author=cp.RUNTIME_ACK_AUTHORS["claude"], body=f"GATE declared g1 {WO} by claude"
    )
    cleared = comment(
        12, author=cp.RUNTIME_ACK_AUTHORS["claude"], body=f"GATE cleared g1 {WO} by claude"
    )
    records = [declared]
    if kind in {"own-clear", "redeclaration"}:
        records.append(cleared)
    if kind == "foreign-clear":
        cleared["body"] = f"GATE cleared g1 {WO} by codex"
        cleared["user"]["login"] = cp.RUNTIME_ACK_AUTHORS["codex"]
        records.append(cleared)
    if kind == "redeclaration":
        records.append(dict(declared, id=13))
    if kind.startswith("edited"):
        declared["updated_at"] = "2026-10-09T01:00:00Z"
        if kind == "edited-untrusted":
            declared["user"]["login"] = "attacker"
    if kind == "hidden-gate":
        declared["body"] = "<!-- " + declared["body"] + " -->"
    github.histories[1].extend(records)
    assert github.evaluate()[0] is (kind in {"own-clear", "edited-untrusted"})
    assert_cleanup(github)


@pytest.mark.parametrize(
    "kind",
    [
        "page-two",
        "same-second",
        "edited-prose",
        "third-reviewer",
        "principal",
        "hidden",
        "unicode",
        "list-rendered",
    ],
)
def test_canonical_later_veto_presentations(github, kind):
    block = comment(11, decision="BLOCK")
    if kind == "page-two":
        github.histories[2] = [[comment()], [block]]
    else:
        github.histories[2].append(block)
    if kind == "edited-prose":
        block.update(body="changed prose", updated_at="2026-10-09T01:00:00Z")
    if kind == "third-reviewer":
        block["body"] = block["body"].replace("reviewer=codex", "reviewer=human")
    if kind == "principal":
        block["user"] = {"login": "TobiasEdman", "type": "User"}
    if kind == "hidden":
        block["body"] = "<!-- " + block["body"] + " -->"
    if kind == "unicode":
        block["body"] = block["body"].replace("VERDICT", "ＶＥＲＤＩＣＴ")
    if kind == "list-rendered":
        block["body"] = "- " + block["body"]
    assert not github.evaluate()[0]
    assert_cleanup(github)


@pytest.mark.parametrize(
    "kind",
    [
        "partial-error",
        "missing-review",
        "missing-suite",
        "unknown-status",
        "unknown-conclusion",
        "duplicate-node",
        "count-drift",
        "cursor-loop",
        "wrong-commit",
        "wrong-repo",
        "wrong-pull",
        "unknown-union",
        "missing-rollup",
    ],
)
def test_graphql_partial_unknown_or_inconsistent_pages_refuse(github, kind):
    github.rollup_pages = [[check("one")], [check("two")]]

    def mutate(m, p, b, d, h):
        if p != "/graphql":
            return
        if kind == "partial-error":
            d["errors"] = [{"message": "field denied"}]
        if b["operationName"] == "VerifiedGatePull":
            if kind == "missing-review":
                del d["data"]["repository"]["pullRequest"]["reviewDecision"]
            return
        pull = d["data"]["node"]
        commit = pull["commits"]["nodes"][0]["commit"]
        connection = commit["statusCheckRollup"]["contexts"]
        item = connection["nodes"][0]
        if kind == "missing-suite":
            del item["checkSuite"]
        if kind == "unknown-status":
            item["status"] = "NOT_KNOWN"
        if kind == "unknown-conclusion":
            item["conclusion"] = "ERROR"
        if kind == "duplicate-node":
            item["id"] = "repeated"
        if kind == "count-drift" and b["variables"]["after"]:
            connection["totalCount"] += 1
        if kind == "cursor-loop":
            connection["pageInfo"].update(hasNextPage=True, endCursor="cursor-0")
        if kind == "wrong-commit":
            commit["oid"] = LIVE
        if kind == "wrong-repo":
            pull["repository"]["id"] = "foreign"
        if kind == "wrong-pull":
            pull["id"] = "foreign"
        if kind == "unknown-union":
            item["__typename"] = "NewCheck"
        if kind == "missing-rollup":
            del commit["statusCheckRollup"]

    github.mutate = mutate
    assert not github.evaluate()[0]
    assert_cleanup(github)


def _spec_operations():
    text = (Path(__file__).resolve().parents[1] / "docs/verified-reviewer-integration.md").read_text()
    spec = json.loads(re.search(r"```json\n(.*?)\n```", text, re.S).group(1))
    return {op["id"]: op["query"] for op in spec["allowed_readonly_graphql"]["operations"]}


def _parse_graphql_query(source):
    """Parse the query-operation subset Q01/Q02 use; raise ValueError on any syntax error."""
    tokens = re.findall(r"\.\.\.|[!$():{}=@\[\]|]|-?\d+|[_A-Za-z][_0-9A-Za-z]*|\"[^\"]*\"|[^\s,]", source)
    position = 0

    def peek():
        return tokens[position] if position < len(tokens) else None

    def take(expected=None):
        nonlocal position
        token = peek()
        if token is None or (expected is not None and token != expected):
            raise ValueError(f"expected {expected or 'token'}, got {token} at token {position}")
        position += 1
        return token

    def name():
        token = take()
        if not re.fullmatch(r"[_A-Za-z][_0-9A-Za-z]*", token):
            raise ValueError(f"expected name, got {token}")
        return token

    def value():
        if peek() == "$":
            take("$")
            return name()
        token = take()
        if not re.fullmatch(r"-?\d+|\"[^\"]*\"|[_A-Za-z][_0-9A-Za-z]*", token):
            raise ValueError(f"invalid value {token}")
        return token

    def pairs(read_key, read_value):
        take("(")
        while peek() != ")":
            read_key()
            take(":")
            read_value()
        take(")")

    def variable():
        take("$")
        name()

    def type_ref():
        name()
        if peek() == "!":
            take("!")

    def selection_set():
        take("{")
        if peek() == "}":
            raise ValueError("empty selection set")
        while peek() != "}":
            if peek() == "...":
                take("...")
                take("on")
                name()
                selection_set()
            else:
                name()
                if peek() == "(":
                    pairs(name, value)
                if peek() == "{":
                    selection_set()
        take("}")

    take("query")
    name()
    if peek() == "(":
        pairs(variable, type_ref)
    selection_set()
    if peek() is not None:
        raise ValueError(f"trailing token {peek()}")


def test_source_queries_equal_the_amended_spec_and_parse():
    spec = _spec_operations()
    assert (Q01, Q02) == (spec["Q01"], spec["Q02"])
    for query in (Q01, Q02):
        _parse_graphql_query(query)
    assert "checkSuite { id }" in Q02 and "workflowRun" not in Q02


@pytest.mark.parametrize(
    "broken",
    [
        Q02.replace("checkSuite { id }", "checkSuite { workflowRun { event workflow { name } } }")[:-2],
        Q02[:-1],
        Q02 + " }",
        Q02.replace("checkSuite { id }", "checkSuite { }"),
        Q02.replace("(first: 100, after: $after)", "(first: 100, after: $after"),
        Q01.replace("$number: Int!", "number: Int!"),
    ],
)
def test_graphql_syntax_check_rejects_the_released_brace_defect(broken):
    with pytest.raises(ValueError):
        _parse_graphql_query(broken)


@pytest.mark.parametrize(
    "conclusions,expected",
    [
        (("FAILURE", "SUCCESS"), [{"name": "test", "bucket": "pass"}]),
        (("SUCCESS", "FAILURE"), [{"name": "test", "bucket": "fail"}]),
    ],
)
def test_rerun_attempts_in_one_suite_collapse_across_pages(github, conclusions, expected):
    later = datetime.fromtimestamp(NOW - 1, timezone.utc).isoformat()
    github.rollup_pages = [
        [check("attempt-1", conclusion=conclusions[0])],
        [check("attempt-2", conclusion=conclusions[1], started=later)],
    ]
    allowed, _, snapshot = github.evaluate()
    assert snapshot["checks"] == expected
    assert allowed is (expected[0]["bucket"] == "pass")
    assert_cleanup(github)


@pytest.mark.parametrize(
    "empty_contract,advisory,allowed",
    [
        (False, "FAILURE", True),
        (True, "FAILURE", False),
        (False, "SKIPPED", True),
        (True, "SKIPPED", False),
        (True, "SUCCESS", True),
    ],
)
def test_required_contract_controls_advisory_scoring(github, empty_contract, advisory, allowed):
    if empty_contract:
        github.required = []
    github.rollup_pages[0].append(check("advisory", name="lint", conclusion=advisory))
    assert github.evaluate()[0] is allowed
    assert_cleanup(github)


@pytest.mark.parametrize(
    "kind",
    [
        "no-rollup",
        "empty-contexts",
        "status-only-bound",
        "old-created-status-conflict",
        "older-tie-superseded",
    ],
)
def test_status_namespace_empty_rollup_and_started_at_selection(github, kind):
    if kind == "empty-contexts":
        github.rollup_pages = [[]]
    if kind in {"status-only-bound", "old-created-status-conflict"}:
        github.rollup_pages = [
            [
                {
                    "__typename": "StatusContext",
                    "id": "status1",
                    "context": "test",
                    "state": "SUCCESS",
                    "createdAt": STAMP,
                }
            ]
        ]
        if kind == "status-only-bound":
            github.run_pages = [[]]
        else:
            github.rollup_pages[0].append(
                {
                    "__typename": "StatusContext",
                    "id": "status2",
                    "context": "test",
                    "state": "FAILURE",
                    "createdAt": "2020-01-01T00:00:00Z",
                }
            )
    if kind == "older-tie-superseded":
        github.rollup_pages = [
            [check("old1", conclusion="FAILURE"), check("old2")],
            [check("new", started="2026-10-09T01:00:00Z")],
        ]
    if kind == "no-rollup":

        def mutate(m, p, b, d, h):
            if p == "/graphql" and b["operationName"] == "VerifiedGateChecks":
                d["data"]["node"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None

        github.mutate = mutate
    assert github.evaluate()[0] is (kind == "older-tie-superseded")
    assert_cleanup(github)


@pytest.mark.parametrize(
    "kind", ["request", "bytes", "wall", "items", "pages", "expired", "mint-bytes", "mint-wall"]
)
def test_exhausted_evidence_budget_cannot_suppress_cleanup(github, kind):
    triggered = False

    def mutate(m, p, b, d, h):
        nonlocal triggered
        trigger = p.endswith("/access_tokens") if kind.startswith("mint-") else p == PREFIX
        if trigger and not triggered:
            triggered = True
            if kind == "request":
                github.reader._requests = 256
            if kind in {"bytes", "mint-bytes"}:
                github.reader._bytes = 32 * 1024 * 1024
            if kind in {"wall", "mint-wall"}:
                github.monotonic += 121
            if kind == "expired":
                github.clock += 3601
        if p.endswith("/rules/branches/main"):
            if kind == "items":
                d.extend({"type": "required_signatures"} for _ in range(101))
            if kind == "pages":
                h["Link"] = f'<https://api.github.com{p}?per_page=100&page=101>; rel="next"'

    github.mutate = mutate
    assert not github.evaluate()[0]
    assert_cleanup(github)
    assert github.reader.read_at is None


@pytest.mark.parametrize("kind", ["failure", "timeout"])
def test_cleanup_failure_does_not_turn_evidence_failure_into_success(github, kind):
    github.required = [{"context": "missing", "app_id": 99}]

    def mutate(m, p, b, d, h):
        if m == "DELETE":
            if kind == "failure":
                raise OSError("synthetic delete failure")
            raise TimeoutError("synthetic delete timeout")

    github.mutate = mutate
    allowed, failures, _ = github.evaluate()
    assert not allowed and "ci-terminal-green" in failures
    assert "verified-reader: credential cleanup failed" in failures
    assert github.reader.cleanup_status == "failed" and github.closed
    assert sum(m == "DELETE" for m, _, _, _ in github.calls) == 1


def test_reader_owned_timestamp_after_evidence_before_cleanup(github):
    refs = 0

    def mutate(m, p, b, d, h):
        nonlocal refs
        if p.endswith("/git/ref/heads/main"):
            refs += 1
            if refs == 2:
                github.monotonic += 120
                github.clock += 120
        if m == "DELETE":
            github.clock += 10

    github.mutate = mutate
    allowed, failures, snapshot = cp.merge_gate_reading(
        None, None, datetime.fromtimestamp(NOW + 120, timezone.utc), reader=github.reader
    )
    assert allowed, failures
    assert snapshot["read_at"] == datetime.fromtimestamp(
        NOW + 120, timezone.utc
    ).isoformat().replace("+00:00", "Z")
    assert github.clock == NOW + 130
    assert_cleanup(github)


@pytest.mark.parametrize("kind", ["head", "base-ref", "live-base"])
def test_final_tuple_rechecks_cannot_be_skipped(github, kind):
    reads = 0

    def mutate(m, p, b, d, h):
        nonlocal reads
        if p == PREFIX + "/pulls/7":
            reads += 1
            if reads == 2 and kind == "head":
                d["head"]["sha"] = LIVE
            if reads == 2 and kind == "base-ref":
                d["base"]["ref"] = "release"
        if p.endswith("/git/ref/heads/main") and reads >= 2 and kind == "live-base":
            d["object"]["sha"] = LIVE

    github.mutate = mutate
    assert not github.evaluate()[0]
    assert github.reader.read_at is None
    assert_cleanup(github)


def test_human_reader_combination_refuses_before_authentication(github):
    assert not cp.merge_gate_reading(None, None, reader=github.reader, human_approval=True)[0]
    assert github.calls == [] and not github.reader._started


def test_production_sender_constructor_is_restricted_for_every_operation(github, monkeypatch):
    from agentic_task import review_gate_reader as module

    modes = []

    def factory(*, inherit_network_environment):
        modes.append(inherit_network_environment)
        return github

    monkeypatch.setattr(module, "BoundedGitHubSender", factory)
    github.reader._sender = None
    assert github.evaluate()[0]
    assert modes == [False]
    assert_cleanup(github)


@pytest.mark.parametrize("limit", ["requests", "bytes", "pages", "pull-files"])
def test_actual_complete_responses_exhaust_aggregate_limits_and_still_revoke(github, limit):
    if limit == "requests":
        pages = [[comment(100 + n, author="untrusted", body="ordinary prose")] for n in range(90)]
        pages.append([comment()])
        github.histories = [deepcopy(pages) for _ in range(3)]
    elif limit == "bytes":
        github.rules_pages = [
            [{"type": "required_signatures", "padding": "x" * 900000}] for _ in range(40)
        ]
    elif limit == "pages":
        github.rules_pages = [[{"type": "required_signatures"}] for _ in range(101)]
    else:
        github.live = LIVE
        github.files_pages = [
            [{"filename": f"candidate-{page}-{n}.py"} for n in range(100)] for page in range(30)
        ]
    assert not github.evaluate()[0]
    assert_cleanup(github)
    assert github.reader.read_at is None
    if limit == "requests":
        assert github.reader._requests == 256
        assert len(github.calls) == 257
    elif limit == "bytes":
        assert github.reader._bytes > 32 * 1024 * 1024
        assert github.reader._requests < 256
    elif limit == "pages":
        assert sum(p.endswith("/rules/branches/main") for _, p, _, _ in github.calls) == 100
    else:
        assert sum(p.endswith("/pulls/7/files") for _, p, _, _ in github.calls) == 30


@pytest.mark.parametrize(
    "kind",
    [
        "suite-count-change",
        "suite-head",
        "suite-count-missing",
        "run-count-change",
        "run-count-truncated",
        "duplicate-run",
    ],
)
def test_rest_counts_and_identities_must_remain_complete(github, kind):
    seen = 0
    github.run_pages.append([dict(github.run_pages[0][0], id=2)])

    def mutate(m, p, b, d, h):
        nonlocal seen
        if p.endswith("/check-suites"):
            seen += 1
            if kind == "suite-count-change" and seen == 2:
                d["total_count"] += 1
            if kind == "suite-head":
                d["check_suites"][0]["head_sha"] = LIVE
            if kind == "suite-count-missing":
                del d["total_count"]
        if p.endswith("/check-runs"):
            second = github.calls[-1][2]["page"] == ["2"]
            if kind == "run-count-change" and second:
                d["total_count"] += 1
            if kind == "run-count-truncated":
                d["total_count"] += 1
            if kind == "duplicate-run":
                d["check_runs"][0]["id"] = 1

    github.mutate = mutate
    assert not github.evaluate()[0]
    assert_cleanup(github)


@pytest.mark.parametrize("status", ["IN_PROGRESS", "QUEUED", "REQUESTED", "WAITING", "PENDING"])
def test_pending_check_statuses_never_use_a_success_conclusion(github, status):
    github.rollup_pages[0][0]["status"] = status
    allowed, failures, snapshot = github.evaluate()
    assert not allowed and "ci-terminal-green" in failures
    assert snapshot["checks"] == [{"name": "test", "bucket": "pending"}]
    assert_cleanup(github)


def test_primary_empty_gate_history_is_not_deletion_resistance(github):
    github.histories[1] = []
    github.histories[2] = []
    allowed, failures, snapshot = github.evaluate()
    assert allowed, failures
    assert snapshot["open_declared_gates"] == [] and snapshot["later_blocks"] == 0
    assert_cleanup(github)


def test_caller_authored_reader_adapter_cannot_bypass_authentication():
    from contextlib import nullcontext
    from types import SimpleNamespace

    # This exact adapter produced an allowed result before the entrypoint
    # required the fixed authenticated reader. It uses no key or HTTP source.
    adapter = SimpleNamespace(
        runtime="codex",
        work_object=WO,
        cleanup_status="completed",
        session=nullcontext,
        comments=lambda: [comment()],
        remember_carrier=lambda *args: None,
        bind_verdict=lambda *args: None,
        carrier=lambda identifier: comment(identifier),
        branch=lambda: {"protected": True, "protection": {"enabled": False}},
        rules=lambda: [],
        pull_view=lambda: {
            "state": "OPEN",
            "headRefOid": HEAD,
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "reviewDecision": "",
        },
        rollup=lambda: [{"name": "test", "bucket": "pass"}],
        live_base=lambda: {"ref": "refs/heads/main", "object": {"type": "commit", "sha": BASE}},
        check_runs=lambda sha: [{"name": "test", "app": {"id": 99}}],
        finish=lambda base: STAMP,
    )
    allowed, failures, snapshot = cp.merge_gate_reading(
        None,
        None,
        datetime.fromtimestamp(NOW, timezone.utc),
        reader=adapter,
    )
    assert not allowed and snapshot is None
    assert failures == ["reader must be the fixed authenticated VerifiedGateReader"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner", "../fixture"),
        ("repository", "a/b"),
        ("repository_id", True),
        ("pull_id", 0),
        ("number", -1),
        ("head_sha", "short"),
        ("base_ref", "../main"),
        ("base_ref", "main.lock"),
        ("base_ref", "main~1"),
        ("base_ref", "main\n"),
        ("base_ref", "a//b"),
        ("base_ref", "@{x}"),
    ],
)
def test_immutable_expectations_refuse_invalid_route_inputs(github, field, value):
    from dataclasses import asdict

    fields = asdict(github.reader.target)
    fields[field] = value
    with pytest.raises(cp.ProtocolError, match="invalid"):
        ReviewTarget(**fields)
    assert github.calls == []


def test_reader_target_and_runtime_properties_are_read_only(github):
    with pytest.raises(AttributeError):
        github.reader.target = github.reader.target
    with pytest.raises(AttributeError):
        github.reader.runtime = "claude"


@pytest.mark.parametrize("runtime,slug", [
    ("codex", cp.RUNTIME_APP_SLUGS["claude"]),
    ("unknown-runtime", cp.RUNTIME_APP_SLUGS["codex"]),
])
def test_reviewer_runtime_binding_rejects_before_http(github, pem, runtime, slug):
    refused = None
    try:
        VerifiedGateReader(
            github.reader.target,
            reviewer=AppIdentity(11, "reviewer-node", slug, pem),
            runtime=runtime,
            read_app=AppIdentity(12, "read-node", "reader-app", pem),
            installation_id=13,
            sender=github,
            clock=lambda: github.clock,
            monotonic=lambda: github.monotonic,
        )
    except cp.ProtocolError as error:
        refused = str(error)
    assert refused == "verified-reader: reviewer identity mismatch"
    assert github.calls == []


def test_wrong_runtime_app_cannot_authenticate_a_matching_caller_identity(github, pem):
    other_slug = cp.RUNTIME_APP_SLUGS["claude"]

    def mutate(method, path, body, data, headers):
        if path == "/app" and github.app_phase == 1:
            data["slug"] = other_slug

    github.mutate = mutate
    refused = None
    try:
        candidate = VerifiedGateReader(
            github.reader.target,
            reviewer=AppIdentity(11, "reviewer-node", other_slug, pem),
            runtime="codex",
            read_app=AppIdentity(12, "read-node", "reader-app", pem),
            installation_id=13,
            sender=github,
            clock=lambda: github.clock,
            monotonic=lambda: github.monotonic,
        )
    except cp.ProtocolError as error:
        refused = str(error)
    else:
        # If constructor binding disappears, exercise the actual signed HTTP
        # exchange: its /app response agrees with the caller's wrong App.
        # The canonical PASS still names codex as reviewer of claude's work.
        github.reader = candidate
        allowed, failures, _ = github.evaluate()
        assert not allowed, "another runtime's App authenticated the canonical PASS"
        assert failures, "wrong-runtime authentication must fail closed"
    assert refused == "verified-reader: reviewer identity mismatch"
    assert github.calls == []


@pytest.mark.parametrize("kind", ["gql-head", "bind-head"])
def test_canonical_tuple_refusals_identify_the_guard(github, kind):
    if kind == "gql-head":
        github.view["headRefOid"] = LIVE
        expected = "verified-reader: GraphQL target tuple mismatch"
    else:
        for history in github.histories:
            history[0]["body"] = history[0]["body"].replace("head=" + HEAD, "head=" + LIVE)
        expected = "verified-reader: selected verdict target or reviewer mismatch"
    allowed, failures, snapshot = github.evaluate()
    assert github.reader.failure_reason == expected
    assert failures == [expected]
    assert not allowed and snapshot is None
    assert github.reader.read_at is None
    assert_cleanup(github)


def test_authenticated_comparison_rejects_repeated_commit_entries(github):
    github.live = LIVE
    # Distinct-count equality still holds. Only the entry-count guard rejects
    # this response before the canonical collector can discard its error.
    github.comparison["commits"].append({"sha": LIVE})
    assert len(github.comparison["commits"]) > github.comparison["total_commits"]
    assert len({c["sha"] for c in github.comparison["commits"]}) == github.comparison["total_commits"]
    refusal = None
    try:
        with github.reader.session():
            verdict = cp.latest_pass_verdict(WO, "codex", reader=github.reader)
            github.reader.bind_verdict(verdict)
            live = github.reader.live_base()["object"]["sha"]
            github.reader.compare(verdict["base_sha"], live)
    except cp.ProtocolError as error:
        refusal = str(error)
    expected = "verified-reader: incomplete comparison span"
    assert refusal == expected
    assert github.reader.failure_reason == expected
    assert github.reader.read_at is None
    assert_cleanup(github)


@pytest.mark.parametrize("phase", [0, 1, 2])
def test_comment_identity_cannot_repeat_across_pages(github, phase):
    duplicate = comment(11, author="untrusted", body="ordinary prose")
    github.histories[phase] = [[comment(), duplicate], [deepcopy(duplicate)]]
    allowed, failures, snapshot = github.evaluate()
    expected = "verified-reader: missing or repeated collection identity"
    assert not allowed and snapshot is None
    assert github.reader.failure_reason == expected
    assert failures == [expected]
    pages = [query["page"] for _, path, query, _ in github.calls
             if path == PREFIX + "/issues/7/comments"]
    assert pages[-2:] == [["1"], ["2"]]
    assert github.reader.read_at is None
    assert_cleanup(github)


def test_selected_carrier_extra_prose_cannot_change_the_authenticated_body(github):
    original = deepcopy(github.histories[0][0])

    def mutate(method, path, body, data, headers):
        if path == PREFIX + "/issues/comments/10":
            data["body"] += "\n\nAdditional ordinary prose."
            assert data["body"].splitlines()[0] == original["body"]
            assert data["updated_at"] == original["updated_at"]

    github.mutate = mutate
    allowed, failures, snapshot = github.evaluate()
    assert not allowed and snapshot is None
    assert failures == ["durable-verdict: verified-reader: selected carrier body changed"]
    assert github.reader.read_at is None
    assert_cleanup(github)


def test_graphql_terminal_page_must_deliver_the_reported_count(github):
    def mutate(method, path, body, data, headers):
        if path == "/graphql" and body["operationName"] == "VerifiedGateChecks":
            connection = data["data"]["node"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
            assert connection["pageInfo"]["hasNextPage"] is False
            connection["totalCount"] = len(connection["nodes"]) + 1

    github.mutate = mutate
    allowed, failures, snapshot = github.evaluate()
    expected = "verified-reader: GraphQL collection incomplete"
    assert not allowed and snapshot is None
    assert github.reader.failure_reason == expected
    assert failures == [expected]
    assert github.reader.read_at is None
    assert_cleanup(github)


def test_far_future_mint_expiry_is_rejected_and_revoked(github):
    def mutate(method, path, body, data, headers):
        if path.endswith("/access_tokens"):
            data["expires_at"] = datetime.fromtimestamp(NOW + 86400, timezone.utc).isoformat()

    github.mutate = mutate
    allowed, failures, snapshot = github.evaluate()
    expected = "verified-reader: invalid read-token expiry"
    assert not allowed and snapshot is None
    assert github.reader.failure_reason == expected
    assert failures == [expected]
    assert not any(path == PREFIX for _, path, _, _ in github.calls)
    assert_cleanup(github)
