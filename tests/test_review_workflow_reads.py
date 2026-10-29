"""Synthetic HTTP proofs for the supplemental reader; no credentials or network."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from agentic_task import comms_protocol as canonical
from agentic_task.github_app import HTTPResponse
from agentic_task.review_gate_reader import AppIdentity, ReviewTarget
from agentic_task.review_workflow_reads import (
    CoordinatorIdentity, WorkflowReadError, WorkflowReadSession, WorkflowTarget,
    WORKFLOW_READ_PERMISSIONS,
)

HEAD, BASE, MERGE, LATER = (character * 40 for character in "1234")
NOW = 1791504000.0
STAMP = datetime.fromtimestamp(NOW - 30, timezone.utc).isoformat()
PREFIX = "/repos/fixture/repository"
PULL = PREFIX + "/pulls/7"
COMMENT = PREFIX + "/issues/comments/19"
MINT = "/app/installations/13/access_tokens"
APP = "multi-agentic-coordinator"


@pytest.fixture(scope="module")
def pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def target():
    return WorkflowTarget("fixture", "repository", 101, "repo-node", 7, 202, "pull-node",
                          HEAD, "main", "feature", BASE)


def coordinator():
    return CoordinatorIdentity(20, "coordinator-node", APP, 21, 22, "bot-node")


def actor():
    return {"id": 22, "node_id": "bot-node", "login": APP + "[bot]", "type": "Bot"}


def commit(index, author="claude"):
    return {"sha": f"{index + 100:040x}", "commit": {
        "author": {"email": {"claude": "noreply@anthropic.com", "codex": "noreply@openai.com",
                              "mistral": "noreply@mistral.ai", "human": "person@example.test"}[author]},
        "message": "Add bounded behavior"}}


class SyntheticWorkflowGitHub:
    """Real JSON transport and JWT verification against an offline exact-route peer."""
    def __init__(self, pem, *, runtime="codex", purpose="preflight", count=1):
        self.pem, self.runtime, self.purpose = pem, runtime, purpose
        self.calls = []
        self.closed = False
        self.clock, self.monotonic = NOW, 100.0
        self.transform = lambda method, path, data, headers: data
        self.wire = lambda method, path, response: response
        self.repository = {"id": 101, "node_id": "repo-node", "full_name": "fixture/repository",
                           "default_branch": "main"}
        self.pull = {"id": 202, "node_id": "pull-node", "number": 7, "state": "open",
                     "draft": False, "merged": False, "commits": count,
                     "head": {"ref": "feature", "sha": HEAD, "repo": deepcopy(self.repository)},
                     "base": {"ref": "main", "sha": BASE, "repo": deepcopy(self.repository)}}
        author = "claude" if runtime == "codex" else "codex"
        self.commits = [commit(i, author) for i in range(count)]
        if self.commits:
            self.commits[-1]["sha"] = HEAD
        body = (f"VERDICT PASS fixture/repository#7 head={HEAD} baseRefName=main base={BASE} "
                f"reviewer={runtime} author={author}")
        self.comment = {"id": 19, "url": "https://api.github.com" + COMMENT,
                        "html_url": "https://github.com/fixture/repository/pull/7#issuecomment-19",
                        "issue_url": "https://api.github.com" + PREFIX + "/issues/7",
                        "body": body, "created_at": STAMP, "updated_at": STAMP, "user": actor(),
                        "performed_via_github_app": {"id": 20, "node_id": "coordinator-node", "slug": APP}}
        self.base = BASE
        self.parents = [BASE, HEAD]
        self.reader = self.make_reader()

    def make_reader(self, **overrides):
        options = {"purpose": self.purpose, "runtime": self.runtime,
                   "read_app": AppIdentity(12, "read-node", "reader-app", self.pem),
                   "installation_id": 13, "sender": self,
                   "clock": lambda: self.clock, "monotonic": lambda: self.monotonic}
        if self.purpose == "preflight":
            options["reviewer"] = AppIdentity(11, "reviewer-node", canonical.RUNTIME_APP_SLUGS[self.runtime], self.pem)
        else:
            options["coordinator"] = coordinator()
        options.update(overrides)
        return WorkflowReadSession(target(), **options)

    def merged(self):
        self.pull.update(state="closed", merged=True, merge_commit_sha=MERGE, merged_by=actor())
        self.pull["base"]["sha"] = MERGE
        self.base = MERGE

    @property
    def digest(self):
        return hashlib.sha256(self.comment["body"].encode("utf-8")).hexdigest()

    def close(self):
        self.closed = True

    def __call__(self, method, url, headers, raw, timeout, limit):
        import jwt
        from cryptography.hazmat.primitives import serialization
        assert url.startswith("https://api.github.com/") and 0 < timeout <= 15 and limit == 1048576
        parsed = urlsplit(url)
        path = parsed.path + (("?" + parsed.query) if parsed.query else "")
        body = json.loads(raw) if raw is not None else None
        version = "2022-11-28" if self.purpose == "observe-integration" and path == PULL else "2026-03-10"
        assert headers["X-GitHub-Api-Version"] == version
        if path.startswith("/app"):
            claims = jwt.decode(headers["Authorization"].removeprefix("Bearer "),
                                serialization.load_pem_private_key(self.pem, None).public_key(),
                                algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
            assert claims["iss"] in {"11", "12"} and claims["exp"] - claims["iat"] == 360
        else:
            assert headers["Authorization"] == "Bearer synthetic-fixture-token"
        self.calls.append((method, path, deepcopy(body)))
        response_headers = {}
        status = 200
        if path == "/app":
            data = ({"id": 11, "node_id": "reviewer-node", "slug": canonical.RUNTIME_APP_SLUGS[self.runtime]}
                    if claims["iss"] == "11" else {"id": 12, "node_id": "read-node", "slug": "reader-app"})
        elif path == "/app/installations/13":
            data = {"id": 13, "app_id": 12, "app_slug": "reader-app", "suspended_at": None}
        elif path == MINT:
            assert method == "POST" and body == {"repository_ids": [101], "permissions": WORKFLOW_READ_PERMISSIONS}
            data = {"token": "synthetic-fixture-token", "expires_at": datetime.fromtimestamp(NOW + 3600, timezone.utc).isoformat(),
                    "permissions": dict(WORKFLOW_READ_PERMISSIONS), "repositories": [deepcopy(self.repository)],
                    "repository_selection": "selected"}
        elif path == PREFIX:
            assert method == "GET"
            data = deepcopy(self.repository)
        elif path == PULL:
            assert method == "GET"
            data = deepcopy(self.pull)
        elif path == PREFIX + "/git/ref/heads/main":
            data = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.base}}
        elif parsed.path == PULL + "/commits":
            assert method == "GET" and self.purpose == "preflight"
            query = parse_qs(parsed.query)
            assert set(query) == {"page", "per_page"} and query["per_page"] == ["100"]
            page = int(query["page"][0])
            assert 1 <= page <= 3
            data = deepcopy(self.commits[(page - 1) * 100:page * 100])
            if page * 100 < len(self.commits):
                response_headers["Link"] = (f'<https://api.github.com{PULL}/commits?per_page=100&page={page + 1}>; rel="next"')
        elif path == COMMENT:
            assert self.purpose == "observe-publication" and method == "GET"
            data = deepcopy(self.comment)
        elif path == PREFIX + "/git/commits/" + MERGE:
            assert self.purpose == "observe-integration" and method == "GET"
            data = {"sha": MERGE, "parents": [{"sha": sha} for sha in self.parents]}
        elif path == "/installation/token":
            assert method == "DELETE" and body is None
            data, status = {}, 204
        else:
            raise AssertionError("unexpected synthetic route")
        data = self.transform(method, path, data, response_headers)
        response = HTTPResponse(status, response_headers, b"" if status == 204 else json.dumps(data).encode(), url)
        return self.wire(method, path, response)


def run_preflight(peer, **options):
    with peer.reader.session():
        result = peer.reader.preflight(**options)
    return result


def observe(peer, **options):
    with peer.reader.session():
        if peer.purpose == "observe-publication":
            result = peer.reader.observe_publication(comment_id=options.pop("comment_id", 19),
                                                      body_sha256=options.pop("body_sha256", peer.digest), **options)
        else:
            result = peer.reader.observe_integration(gate_base=options.pop("gate_base", BASE), **options)
    return result


def mutate_at(peer, path, mutate):
    old = peer.transform
    def transform(method, actual_path, data, headers):
        data = old(method, actual_path, data, headers)
        if actual_path == path:
            mutate(data)
        return data
    peer.transform = transform


def assert_cleanup(peer, expected="completed"):
    assert peer.closed and peer.reader.cleanup_status == expected
    assert sum(method == "POST" for method, _, _ in peer.calls) <= 1
    assert sum(method == "DELETE" for method, _, _ in peer.calls) == (0 if expected == "not-attempted" else 1)
    assert all(method in {"GET", "POST", "DELETE"} for method, _, _ in peer.calls)


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("count", [1, 100, 101, 200, 201, 250])
def test_preflight_complete_attribution_both_directions(pem, runtime, count):
    peer = SyntheticWorkflowGitHub(pem, runtime=runtime, count=count)
    expected_author = "codex" if runtime == "claude" else "claude"
    result = run_preflight(peer, author_runtime=expected_author)
    assert result["author_runtime"] == expected_author and len(result["commits"]) == count
    assert result["live_base"] == BASE and result["pull"]["head"]["sha"] == HEAD
    assert type(peer.reader.target.gate_target) is ReviewTarget
    assert peer.reader.target.gate_target.head_sha == HEAD
    assert_cleanup(peer)
    assert sum(path == PULL for _, path, _ in peer.calls) == 2
    assert sum(path.endswith("/git/ref/heads/main") for _, path, _ in peer.calls) == 2
    with pytest.raises(WorkflowReadError, match="single_use"):
        with peer.reader.session():
            pass


@pytest.mark.parametrize("field,value", [("app_id", True), ("installation_id", 0), ("bot_id", -1),
                                         ("slug", "arbitrary-app"), ("node_id", "bad/value"), ("bot_node_id", "x")])
def test_coordinator_configuration_strict(field, value):
    with pytest.raises(WorkflowReadError):
        replace(coordinator(), **{field: value})


@pytest.mark.parametrize("field,value", [("head_sha", HEAD.upper().replace("1", "A")), ("base_sha", "short"),
                                         ("head_ref", "main"), ("head_ref", "refs/../bad"), ("number", True)])
def test_target_configuration_strict(field, value):
    with pytest.raises(ValueError):
        replace(target(), **{field: value})


@pytest.mark.parametrize("case", ["runtime", "purpose", "reviewer_slug", "reviewer_missing", "coordinator_extra",
                                  "coordinator_missing", "reviewer_extra", "installation_bool", "target_subclass"])
def test_role_configuration_fails_before_http(pem, case):
    peer = SyntheticWorkflowGitHub(pem)
    changes = {"runtime": {"runtime": "human"}, "purpose": {"purpose": "generic"},
               "reviewer_slug": {"reviewer": AppIdentity(11, "reviewer-node", canonical.RUNTIME_APP_SLUGS["claude"], pem)},
               "reviewer_missing": {"reviewer": None}, "coordinator_extra": {"coordinator": coordinator()},
               "coordinator_missing": {"purpose": "observe-publication", "reviewer": None},
               "reviewer_extra": {"purpose": "observe-publication", "coordinator": coordinator()},
               "installation_bool": {"installation_id": True}}
    with pytest.raises(WorkflowReadError):
        if case == "target_subclass":
            class Derived(WorkflowTarget):
                pass
            WorkflowReadSession(Derived(**target().__dict__), purpose="preflight", runtime="codex",
                                read_app=peer.reader._app, reviewer=peer.reader._reviewer, installation_id=13)
        else:
            peer.make_reader(**changes[case])
    assert not peer.calls


@pytest.mark.parametrize("path,field,value", [
    ("/app", "id", True), ("/app", "node_id", "other-node"), ("/app", "slug", "other-app"),
    ("/app/installations/13", "id", True), ("/app/installations/13", "app_id", 99),
    ("/app/installations/13", "app_slug", "other-app"), ("/app/installations/13", "suspended_at", STAMP),
], ids=["app-bool", "app-node", "app-slug", "installation-bool", "installation-app", "installation-slug", "suspended"])
def test_authenticated_app_installation_bindings(pem, path, field, value):
    peer = SyntheticWorkflowGitHub(pem)
    mutate_at(peer, path, lambda data: data.update({field: value}))
    with pytest.raises(WorkflowReadError):
        run_preflight(peer)
    assert not any(method == "POST" for method, _, _ in peer.calls)
    assert_cleanup(peer, "not-attempted")


@pytest.mark.parametrize("field,value", [
    ("expires_at", "not-time"), ("expires_at", datetime.fromtimestamp(NOW, timezone.utc).isoformat()),
    ("expires_at", datetime.fromtimestamp(NOW + 7200, timezone.utc).isoformat()),
    ("permissions", {**WORKFLOW_READ_PERMISSIONS, "actions": "read"}),
    ("permissions", {**WORKFLOW_READ_PERMISSIONS, "pull_requests": "write"}),
    ("permissions", {"contents": "read", "metadata": "read"}),
    ("repository_selection", "all"), ("repositories", []),
    ("repositories", [{"id": 999, "node_id": "repo-node", "full_name": "fixture/repository"}]),
    ("repositories", [{"id": 101, "node_id": "other-node", "full_name": "fixture/repository"}]),
    ("repositories", [{"id": 101, "node_id": "repo-node", "full_name": "fixture/other"}]),
], ids=["bad-expiry", "expired", "overlong-expiry", "extra-permission", "write-permission", "missing-permission",
        "all-repos", "no-repo", "wrong-repo-id", "wrong-repo-node", "wrong-repo-name"])
def test_rejected_minted_envelope_retains_bearer_for_cleanup(pem, field, value):
    peer = SyntheticWorkflowGitHub(pem)
    mutate_at(peer, MINT, lambda data: data.update({field: value}))
    with pytest.raises(WorkflowReadError):
        run_preflight(peer)
    assert_cleanup(peer)
    assert not any(path == PREFIX for _, path, _ in peer.calls)
    assert peer.reader._token is None


@pytest.mark.parametrize("case", ["lost-response", "unusable-bearer", "missing-bearer"])
def test_uncertain_mint_without_captured_token_is_not_cleanup_success(pem, case):
    peer = SyntheticWorkflowGitHub(pem)
    def mutation(method, path, data, headers):
        if path == MINT:
            if case == "lost-response":
                raise RuntimeError("synthetic-fixture-token must never appear")
            if case == "unusable-bearer":
                data["token"] = "bad\nvalue"
            else:
                del data["token"]
        return data
    peer.transform = mutation
    with pytest.raises(WorkflowReadError) as caught:
        run_preflight(peer)
    assert "synthetic-fixture-token" not in str(caught.value)
    assert peer.reader.cleanup_status == "uncertain" and peer.closed
    assert sum(method == "POST" for method, _, _ in peer.calls) == 1
    assert not any(method == "DELETE" for method, _, _ in peer.calls)


@pytest.mark.parametrize("field,value", [("id", True), ("node_id", "other-node"), ("full_name", "fixture/other"),
                                         ("default_branch", "other")])
def test_repository_binding_and_default_base(pem, field, value):
    peer = SyntheticWorkflowGitHub(pem)
    mutate_at(peer, PREFIX, lambda data: data.update({field: value}))
    with pytest.raises(WorkflowReadError):
        run_preflight(peer)
    assert_cleanup(peer)


@pytest.mark.parametrize("field,value", [("id", 999), ("number", True), ("node_id", "wrong-pull"),
                                         ("state", "closed"), ("draft", True), ("merged", True)])
def test_pull_identity_and_state(pem, field, value):
    peer = SyntheticWorkflowGitHub(pem)
    peer.pull[field] = value
    with pytest.raises(WorkflowReadError):
        run_preflight(peer)
    assert_cleanup(peer)


@pytest.mark.parametrize("side,field,value", [
    ("head", "sha", LATER), ("head", "ref", "other"), ("base", "ref", "other"),
    ("head", "repo", {"id": 999, "node_id": "repo-node", "full_name": "fixture/repository"}),
    ("base", "repo", {"id": 101, "node_id": "other-node", "full_name": "fixture/repository"}),
    ("head", "repo", {"id": 101, "node_id": "repo-node", "full_name": "fixture/fork"}),
], ids=["head-sha", "head-ref", "base-ref", "fork-id", "base-node", "fork-name"])
def test_pull_ref_bindings(pem, side, field, value):
    peer = SyntheticWorkflowGitHub(pem)
    peer.pull[side][field] = value
    with pytest.raises(WorkflowReadError):
        run_preflight(peer)
    assert_cleanup(peer)


@pytest.mark.parametrize("case", ["head", "base", "default", "count", "pull-id"])
def test_final_independent_reads_refuse_changes_after_attribution(pem, case):
    peer = SyntheticWorkflowGitHub(pem)
    def mutation(method, path, data, headers):
        if "/commits?" in path:
            if case == "head":
                peer.pull["head"]["sha"] = LATER
            elif case == "base":
                peer.base = LATER
            elif case == "default":
                peer.repository["default_branch"] = "other"
            elif case == "count":
                peer.pull["commits"] += 1
            else:
                peer.pull["id"] = 999
        return data
    peer.transform = mutation
    with pytest.raises(WorkflowReadError):
        run_preflight(peer)
    assert_cleanup(peer)


@pytest.mark.parametrize("count", [0, True, 251, 300])
def test_commit_count_bounds_before_pagination(pem, count):
    peer = SyntheticWorkflowGitHub(pem)
    peer.pull["commits"] = count
    with pytest.raises(WorkflowReadError, match="commit_count_invalid"):
        run_preflight(peer)
    assert not any("/commits?" in path for _, path, _ in peer.calls)
    assert_cleanup(peer)


@pytest.mark.parametrize("case", ["short", "third-full", "duplicate", "bad-sha", "missing-commit", "missing-author",
                                  "missing-email", "empty-email", "missing-message", "reviewer-author", "reviewer-trailer",
                                  "human-only", "ambiguous", "unsupported-request", "unproven-request", "missing-head"])
def test_complete_independent_attribution(pem, case):
    peer = SyntheticWorkflowGitHub(pem, count=250 if case == "third-full" else 2)
    request = {}
    if case == "short":
        peer.commits.pop()
    elif case == "third-full":
        peer.commits.extend(commit(i) for i in range(250, 300))
    elif case == "duplicate":
        peer.commits[1] = deepcopy(peer.commits[0])
    elif case == "bad-sha":
        peer.commits[0]["sha"] = "invalid"
    elif case == "missing-commit":
        del peer.commits[0]["commit"]
    elif case == "missing-author":
        del peer.commits[0]["commit"]["author"]
    elif case == "missing-email":
        del peer.commits[0]["commit"]["author"]["email"]
    elif case == "empty-email":
        peer.commits[0]["commit"]["author"]["email"] = ""
    elif case == "missing-message":
        del peer.commits[0]["commit"]["message"]
    elif case == "reviewer-author":
        peer.commits[0] = commit(0, "codex")
    elif case == "reviewer-trailer":
        peer.commits[0]["commit"]["message"] += "\nCo-Authored-By: Codex <noreply@openai.com>"
    elif case == "human-only":
        peer.commits = [commit(0, "human"), commit(1, "human")]
        peer.commits[-1]["sha"] = HEAD
    elif case == "ambiguous":
        peer.commits[0] = commit(0, "mistral")
    elif case == "unsupported-request":
        request["author_runtime"] = "human"
    elif case == "missing-head":
        peer.commits[-1]["sha"] = LATER
    else:
        request["author_runtime"] = "mistral"
    with pytest.raises(WorkflowReadError):
        run_preflight(peer, **request)
    assert_cleanup(peer)


def test_explicit_evidenced_author_resolves_multiple_nonreviewer_runtimes(pem):
    peer = SyntheticWorkflowGitHub(pem, count=2)
    peer.commits[0] = commit(0, "mistral")
    assert run_preflight(peer, author_runtime="mistral")["author_runtime"] == "mistral"


def full_pagination_links(peer, *, style="numeric"):
    """Supply GitHub's full Link relations without changing request routes."""
    def transform(method, path, data, headers):
        if path.startswith(PULL + "/commits?"):
            page = int(parse_qs(urlsplit(path).query)["page"][0])
            last = (peer.pull["commits"] + 99) // 100
            relations = []
            if page < last:
                relations.extend((("next", page + 1), ("last", last)))
            if page > 1:
                relations.extend((("prev", page - 1), ("first", 1)))
            links = []
            for index, (relation, number) in enumerate(relations):
                route = (PULL if style == "mixed" and index % 2
                         else "/repositories/101/pulls/7")
                links.append(f'<https://api.github.com{route}/commits?per_page=100&page={number}>; rel="{relation}"')
            if links:
                headers["Link"] = ", ".join(links)
        return data
    peer.transform = transform


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("count", [138, 250])
@pytest.mark.parametrize("style", ["numeric", "mixed"])
def test_numeric_pagination_keeps_fixed_requests_and_complete_attribution(pem, runtime, count, style):
    peer = SyntheticWorkflowGitHub(pem, runtime=runtime, count=count)
    full_pagination_links(peer, style=style)
    result = run_preflight(peer)
    assert result["commits"] == peer.commits
    assert result["author_runtime"] == ("claude" if runtime == "codex" else "codex")
    assert [path for method, path, _ in peer.calls if "/commits?" in path] == [
        PULL + f"/commits?per_page=100&page={page}"
        for page in range(1, (count + 99) // 100 + 1)
    ]
    assert_cleanup(peer)


@pytest.mark.parametrize("route", [
    "/repositories/102/pulls/7", "/repositories/101/pulls/8",
    "/repositories/0101/pulls/7", "/repositories/101/pulls/07",
    "/repositories/%31%30%31/pulls/7", "/repositories/101/pulls/7/",
])
def test_numeric_pagination_rejects_wrong_target_and_path_aliases(pem, route):
    peer = SyntheticWorkflowGitHub(pem, count=138)
    full_pagination_links(peer)
    original = peer.transform
    def transform(method, path, data, headers):
        data = original(method, path, data, headers)
        if "Link" in headers:
            headers["Link"] = headers["Link"].replace("/repositories/101/pulls/7", route)
        return data
    peer.transform = transform
    with pytest.raises(WorkflowReadError, match="pagination_route_mismatch"):
        run_preflight(peer)
    assert_cleanup(peer)
    assert not any(path.endswith("page=2") for _, path, _ in peer.calls)


@pytest.mark.parametrize("case", ["short", "duplicate", "missing-head"])
def test_numeric_pagination_refuses_incomplete_commit_evidence(pem, case):
    peer = SyntheticWorkflowGitHub(pem, count=138)
    full_pagination_links(peer)
    if case == "short":
        peer.commits.pop()
    elif case == "duplicate":
        peer.commits[100] = deepcopy(peer.commits[0])
    else:
        peer.commits[-1]["sha"] = LATER
    code = {"short": "commit_collection_incomplete", "duplicate": "commit_identity_invalid",
            "missing-head": "reviewed_head_missing"}[case]
    with pytest.raises(WorkflowReadError, match=code):
        run_preflight(peer)
    assert_cleanup(peer)


@pytest.mark.parametrize("numeric", [False, True])
@pytest.mark.parametrize("case", ["missing-next", "cross-origin", "query-extra", "query-duplicate", "page-four", "loop",
                                  "duplicate-relation", "duplicate-header", "path-alias", "fragment", "malformed", "wrong-last"])
def test_pagination_metadata_is_complete_and_closed(pem, case, numeric):
    peer = SyntheticWorkflowGitHub(pem, count=101)
    def mutation(method, path, data, headers):
        if path == PULL + "/commits?per_page=100&page=1":
            value = headers["Link"]
            if numeric:
                value = value.replace(PULL, "/repositories/101/pulls/7")
                headers["Link"] = value
            if case == "missing-next":
                headers.clear()
            elif case == "cross-origin":
                headers["Link"] = value.replace("api.github.com", "example.test")
            elif case == "query-extra":
                headers["Link"] = value.replace("page=2>", "page=2&x=1>")
            elif case == "query-duplicate":
                headers["Link"] = value.replace("page=2>", "page=2&page=2>")
            elif case == "page-four":
                headers["Link"] = value.replace("page=2>", "page=4>")
            elif case == "loop":
                headers["Link"] = value.replace("page=2>", "page=1>")
            elif case == "duplicate-relation":
                headers["Link"] = value + ", " + value
            elif case == "duplicate-header":
                headers["link"] = value
            elif case == "path-alias":
                headers["Link"] = value.replace("/pulls/7/", "/pulls/8/")
            elif case == "fragment":
                headers["Link"] = value.replace("page=2>", "page=2#bad>")
            elif case == "malformed":
                headers["Link"] = "not a Link"
            else:
                headers["Link"] += ", " + value.replace('rel="next"', 'rel="last"').replace("page=2>", "page=3>")
        return data
    peer.transform = mutation
    with pytest.raises(WorkflowReadError, match="pagination"):
        run_preflight(peer)
    assert_cleanup(peer)
    assert not any(path.endswith("page=2") for _, path, _ in peer.calls)


@pytest.mark.parametrize("method,path,options", [
    ("POST", "/graphql", {}), ("PUT", PULL + "/merge", {}), ("POST", PREFIX + "/issues/7/comments", {}),
    ("GET", PREFIX + "/issues/7/comments?per_page=100&page=1", {}), ("GET", PREFIX + "/actions/runs", {}),
    ("GET", "https://example.test/api", {}), ("GET", PREFIX + "/git/ref/heads/feature", {}),
    ("GET", PULL + "/commits?per_page=100&page=4", {"array": True}),
    ("GET", PULL + "/commits?page=1&per_page=100", {"array": True}),
    ("GET", COMMENT, {}), ("GET", PREFIX + "/git/commits/" + MERGE, {}),
    ("GET", PREFIX, {"auth": "coordinator"}), ("GET", "/app", {"auth": "installation"}),
    ("GET", PREFIX, {"version": "2022-11-28"}), ("GET", PREFIX, {"body": {}}),
], ids=["graphql", "merge", "comment-write", "comment-discovery", "actions", "external", "head-ref", "page-four",
        "query-alias", "unselected-comment", "unselected-merge", "coordinator-role", "installation-app", "wrong-version", "get-body"])
def test_closed_routes_fail_before_sender(pem, method, path, options):
    peer = SyntheticWorkflowGitHub(pem)
    with peer.reader.session():
        before = len(peer.calls)
        with pytest.raises(WorkflowReadError, match="route_not_allowed"):
            peer.reader._send(method, path, **options)
        assert len(peer.calls) == before
        with pytest.raises(WorkflowReadError, match="session_unavailable"):
            peer.reader.preflight()
    assert_cleanup(peer)


@pytest.mark.parametrize("purpose", ["observe-publication", "observe-integration"])
def test_observation_cannot_authenticate_reviewer_or_list_commits(pem, purpose):
    for method, path, options in [("GET", "/app", {"auth": "reviewer", "jwt": "synthetic"}),
                                  ("GET", PULL + "/commits?per_page=100&page=1", {"array": True})]:
        peer = SyntheticWorkflowGitHub(pem, purpose=purpose)
        with peer.reader.session():
            before = len(peer.calls)
            with pytest.raises(WorkflowReadError, match="route_not_allowed"):
                peer.reader._send(method, path, **options)
            assert len(peer.calls) == before
        assert_cleanup(peer)


def test_one_operation_one_mint_and_no_refresh(pem):
    peer = SyntheticWorkflowGitHub(pem)
    with peer.reader.session():
        peer.reader.preflight()
        with pytest.raises(WorkflowReadError, match="operation_not_allowed"):
            peer.reader.preflight()
    assert_cleanup(peer)
    peer = SyntheticWorkflowGitHub(pem)
    with peer.reader.session():
        before = len(peer.calls)
        with pytest.raises(WorkflowReadError, match="route_not_allowed"):
            peer.reader._send("POST", MINT, auth="reader", jwt="synthetic",
                              body={"repository_ids": [101], "permissions": dict(WORKFLOW_READ_PERMISSIONS)})
        assert len(peer.calls) == before
    assert_cleanup(peer)


@pytest.mark.parametrize("kind", ["requests", "bytes", "time", "expiry"])
def test_evidence_budgets_refuse_and_cleanup_outside_exhausted_budget(pem, kind):
    peer = SyntheticWorkflowGitHub(pem)
    expected = {"requests": "request_budget", "bytes": "byte_budget", "time": "time_budget", "expiry": "token_expired"}[kind]
    with pytest.raises(WorkflowReadError, match=expected):
        with peer.reader.session():
            if kind == "time":
                peer.monotonic += 121
            elif kind == "expiry":
                peer.clock += 3601
            elif kind == "bytes":
                mutate_at(peer, PREFIX, lambda data: data.update(padding="x" * 1_000_000))
            for _ in range(31):
                peer.reader._get(PREFIX)
    assert_cleanup(peer)
    assert len(peer.calls) <= 31
    assert sum(method == "POST" for method, _, _ in peer.calls) == 1


def test_token_captured_before_post_response_time_limit_check(pem):
    peer = SyntheticWorkflowGitHub(pem)
    def mutation(method, path, data, headers):
        if path == MINT:
            peer.monotonic += 121
        return data
    peer.transform = mutation
    with pytest.raises(WorkflowReadError, match="time_budget"):
        run_preflight(peer)
    assert_cleanup(peer)


@pytest.mark.parametrize("case", ["redirect", "oversize", "status", "bad-json", "array", "invalid-header"])
def test_real_json_transport_rejections_are_secret_free_and_cleaned(pem, case):
    peer = SyntheticWorkflowGitHub(pem)
    def wire(method, path, response):
        if path == PULL:
            if case == "redirect":
                return replace(response, url="https://example.test/secret")
            if case == "oversize":
                return replace(response, body=b"x" * (1048576 + 1))
            if case == "status":
                return replace(response, status=403, body=b"synthetic-fixture-token")
            if case == "bad-json":
                return replace(response, body=b"synthetic-fixture-token")
            if case == "array":
                return replace(response, body=b"[]")
            return replace(response, headers={"Link": 42})
        return response
    peer.wire = wire
    with pytest.raises(WorkflowReadError) as caught:
        run_preflight(peer)
    assert str(caught.value) == "workflow_primary_read_failed"
    assert_cleanup(peer)


def test_default_sender_drops_ambient_network_configuration(pem, monkeypatch):
    peer = SyntheticWorkflowGitHub(pem)
    captured = []
    def factory(**kwargs):
        captured.append(kwargs)
        return peer
    monkeypatch.setattr("agentic_task.review_workflow_reads.BoundedGitHubSender", factory)
    peer.reader = peer.make_reader(sender=None)
    run_preflight(peer)
    assert captured == [{"inherit_network_environment": False}]


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_exact_historical_publication_and_tuple_freshness(pem, runtime):
    peer = SyntheticWorkflowGitHub(pem, runtime=runtime, purpose="observe-publication")
    result = observe(peer)
    assert result == {"effect": "confirmed", "tuple_current": True, "creator_attribution": "not_established",
                      "comment_id": 19, "comment_url": peer.comment["html_url"], "body_sha256": peer.digest}
    result["comment_id"] = 999
    assert peer.reader.observation_snapshot["comment_id"] == 19
    assert_cleanup(peer)
    assert sum(path == "/app" for _, path, _ in peer.calls) == 1


@pytest.mark.parametrize("case", ["head", "base", "retarget", "closed", "default"])
def test_historical_comment_confirmation_survives_later_tuple_change(pem, case):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-publication")
    if case == "head":
        peer.pull["head"]["sha"] = LATER
    elif case == "base":
        peer.base = LATER
    elif case == "retarget":
        peer.pull["base"]["ref"] = "other"
    elif case == "closed":
        peer.pull["state"] = "closed"
    else:
        peer.repository["default_branch"] = "other"
    result = observe(peer)
    assert result["effect"] == "confirmed" and result["tuple_current"] is False
    assert_cleanup(peer)


@pytest.mark.parametrize("case", ["id", "api-url", "html-url", "issue-url", "bot-id", "bot-node", "bot-login", "bot-type",
                                  "app-id", "app-node", "app-slug", "app-missing"])
def test_untrusted_comment_producer_or_location_not_confirmed(pem, case):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-publication")
    if case == "id":
        peer.comment["id"] = True
    elif case in {"api-url", "html-url", "issue-url"}:
        field = {"api-url": "url", "html-url": "html_url", "issue-url": "issue_url"}[case]
        peer.comment[field] += "bad"
    elif case.startswith("bot-"):
        field = case.removeprefix("bot-")
        peer.comment["user"][{"node": "node_id"}.get(field, field)] = "other"
    elif case == "app-missing":
        del peer.comment["performed_via_github_app"]
    else:
        field = case.removeprefix("app-")
        peer.comment["performed_via_github_app"][{"node": "node_id"}.get(field, field)] = "other"
    result = observe(peer)
    assert result["effect"] == "not_confirmed" and "comment_id" not in result
    assert_cleanup(peer)


@pytest.mark.parametrize("case", ["edited", "body-digest", "head", "base", "ref", "reviewer", "self-review", "hidden-block",
                                  "duplicate", "noncanonical", "invalid-time", "overlong"])
def test_comment_body_and_canonical_history_binding(pem, case):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-publication")
    digest = None
    if case == "edited":
        peer.comment["updated_at"] = datetime.fromtimestamp(NOW, timezone.utc).isoformat()
    elif case == "body-digest":
        digest = "0" * 64
    elif case in {"head", "base"}:
        peer.comment["body"] = peer.comment["body"].replace(HEAD if case == "head" else BASE, LATER)
    elif case == "ref":
        peer.comment["body"] = peer.comment["body"].replace("baseRefName=main", "baseRefName=other")
    elif case == "reviewer":
        peer.comment["body"] = peer.comment["body"].replace("reviewer=codex author=claude", "reviewer=claude author=codex")
    elif case == "self-review":
        peer.comment["body"] = peer.comment["body"].replace("author=claude", "author=codex")
    elif case == "hidden-block":
        peer.comment["body"] += "\n<!-- " + peer.comment["body"].replace("VERDICT PASS", "VERDICT BLOCK") + " -->"
    elif case == "duplicate":
        peer.comment["body"] += "\n" + peer.comment["body"]
    elif case == "noncanonical":
        peer.comment["body"] = "PASS looks fine"
    elif case == "invalid-time":
        peer.comment["created_at"] = "yesterday"
    else:
        peer.comment["body"] += "\n" + "x" * 48000
    result = observe(peer, body_sha256=digest or peer.digest)
    assert result["effect"] == "not_confirmed" and result["comment_id"] == 19
    assert_cleanup(peer)


def test_unknown_comment_identifier_never_discovers_or_guesses(pem):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-publication")
    assert observe(peer, comment_id=None) == {"effect": "uncertain", "tuple_current": None,
                                             "creator_attribution": "not_established"}
    assert not any("comments" in path or path == PULL for _, path, _ in peer.calls)
    assert_cleanup(peer)


@pytest.mark.parametrize("comment_id", [True, 0, -1, "19", "19?x=1"])
def test_comment_selector_strict_positive_integer(pem, comment_id):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-publication")
    with pytest.raises(WorkflowReadError, match="comment_id_invalid"):
        observe(peer, comment_id=comment_id)
    assert not any("comments" in path for _, path, _ in peer.calls)
    assert_cleanup(peer)


def test_valid_publication_identifier_and_effect_survive_later_read_failure(pem):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-publication")
    seen = 0
    def mutation(method, path, data, headers):
        nonlocal seen
        if path == PULL:
            seen += 1
            if seen == 2:
                raise RuntimeError("synthetic-fixture-token")
        return data
    peer.transform = mutation
    with pytest.raises(WorkflowReadError):
        observe(peer)
    snapshot = peer.reader.observation_snapshot
    assert snapshot["effect"] == "confirmed" and snapshot["comment_id"] == 19 and snapshot["tuple_current"] is None
    assert_cleanup(peer)


def test_exact_historical_merge_uses_ordered_parents_not_postmerge_base(pem):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-integration")
    peer.merged()
    peer.base = LATER
    peer.pull["base"]["sha"] = LATER
    result = observe(peer, expected_merge_sha=MERGE)
    assert result == {"effect": "confirmed", "tuple_current": False, "creator_attribution": "not_established",
                      "merge_sha": MERGE, "parents": [BASE, HEAD]}
    assert_cleanup(peer)
    assert sum(path == PREFIX + "/git/commits/" + MERGE for _, path, _ in peer.calls) == 1


@pytest.mark.parametrize("case", ["state", "merged", "base-ref", "head-ref", "head-sha", "actor-id", "actor-node",
                                  "actor-login", "actor-type", "merge-sha", "expected-sha"])
def test_merge_effect_predicates_and_expected_identifier(pem, case):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-integration")
    peer.merged()
    options = {}
    if case == "state":
        peer.pull["state"] = "open"
    elif case == "merged":
        peer.pull["merged"] = False
    elif case in {"base-ref", "head-ref", "head-sha"}:
        side, field = case.split("-")
        peer.pull[side][field] = "other" if field == "ref" else LATER
    elif case.startswith("actor-"):
        field = case.removeprefix("actor-")
        peer.pull["merged_by"][{"node": "node_id"}.get(field, field)] = "other"
    elif case == "merge-sha":
        peer.pull["merge_commit_sha"] = None
    else:
        options["expected_merge_sha"] = LATER
    result = observe(peer, **options)
    assert result["effect"] == "not_confirmed" and "merge_sha" not in result
    assert not any("/git/commits/" in path for _, path, _ in peer.calls)
    assert_cleanup(peer)


@pytest.mark.parametrize("parents", [[HEAD, BASE], [LATER, HEAD], [BASE, LATER], [BASE], [BASE, HEAD, LATER], []],
                         ids=["reversed", "wrong-base", "wrong-head", "one", "three", "none"])
def test_merge_parent_proof_requires_exact_order_and_count(pem, parents):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-integration")
    peer.merged()
    peer.parents = parents
    result = observe(peer)
    assert result["effect"] == "not_confirmed" and result["merge_sha"] == MERGE
    assert_cleanup(peer)


@pytest.mark.parametrize("case", ["wrong-commit-sha", "moved-readback", "missing-commit", "unreadable-current"])
def test_merge_readback_and_partial_evidence(pem, case):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-integration")
    peer.merged()
    pull_reads = 0
    def mutation(method, path, data, headers):
        nonlocal pull_reads
        if path == PREFIX + "/git/commits/" + MERGE:
            if case == "wrong-commit-sha":
                data["sha"] = LATER
            elif case == "moved-readback":
                peer.pull["base"]["ref"] = "other"
            elif case == "missing-commit":
                raise RuntimeError("lost")
        if path == PULL:
            pull_reads += 1
            if case == "unreadable-current" and pull_reads == 3:
                raise RuntimeError("lost")
        return data
    peer.transform = mutation
    if case in {"missing-commit", "unreadable-current"}:
        with pytest.raises(WorkflowReadError):
            observe(peer)
        result = peer.reader.observation_snapshot
        assert result["effect"] == ("confirmed" if case == "unreadable-current" else "uncertain")
        assert result["tuple_current"] is None
    else:
        result = observe(peer)
        assert result["effect"] == "not_confirmed"
    assert result["merge_sha"] == MERGE
    assert_cleanup(peer)


@pytest.mark.parametrize("purpose", ["observe-publication", "observe-integration"])
def test_failed_cleanup_is_separate_from_confirmed_historical_effect(pem, purpose):
    peer = SyntheticWorkflowGitHub(pem, purpose=purpose)
    if purpose == "observe-integration":
        peer.merged()
    def wire(method, path, response):
        return replace(response, status=500, body=b"failure") if method == "DELETE" else response
    peer.wire = wire
    result = observe(peer)
    assert result["effect"] == "confirmed" and peer.reader.cleanup_status == "failed"
    assert_cleanup(peer, "failed")


def test_disallowed_public_operation_does_not_read_evidence(pem):
    peer = SyntheticWorkflowGitHub(pem)
    with peer.reader.session():
        before = len(peer.calls)
        with pytest.raises(WorkflowReadError, match="operation_not_allowed"):
            peer.reader.observe_integration(gate_base=BASE)
        assert len(peer.calls) == before
    assert_cleanup(peer)


@pytest.mark.parametrize("field,value", [("runtime", []), ("purpose", {})], ids=["runtime-list", "purpose-object"])
def test_malformed_configuration_is_a_stable_refusal(pem, field, value):
    peer = SyntheticWorkflowGitHub(pem)
    with pytest.raises(WorkflowReadError, match="configuration_invalid"):
        peer.make_reader(**{field: value})
    assert not peer.calls


@pytest.mark.parametrize("case", ["wrong-ref", "wrong-type", "bad-sha"])
def test_independent_base_read_is_exact(pem, case):
    peer = SyntheticWorkflowGitHub(pem)
    def mutation(data):
        if case == "wrong-ref":
            data["ref"] = "refs/heads/other"
        elif case == "wrong-type":
            data["object"]["type"] = "tag"
        else:
            data["object"]["sha"] = "short"
    mutate_at(peer, PREFIX + "/git/ref/heads/main", mutation)
    with pytest.raises(WorkflowReadError, match="base_ref_invalid"):
        run_preflight(peer)
    assert_cleanup(peer)


def test_historical_block_publication_is_an_observation_not_an_allow(pem):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-publication")
    peer.comment["body"] = peer.comment["body"].replace("VERDICT PASS", "VERDICT BLOCK")
    result = observe(peer)
    assert result["effect"] == "confirmed" and "allowed" not in result
    assert_cleanup(peer)


def test_cleanup_sender_close_failure_cannot_be_success(pem):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-publication")
    def close():
        peer.closed = True
        raise RuntimeError("synthetic-fixture-token")
    peer.close = close
    assert observe(peer)["effect"] == "confirmed"
    assert_cleanup(peer, "failed")


@pytest.mark.parametrize("case", ["id", "node", "number", "head-repo", "base-repo"])
def test_merge_repository_and_pull_identity_mismatch_never_selects_commit(pem, case):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-integration")
    peer.merged()
    if case == "id":
        peer.pull["id"] = 999
    elif case == "node":
        peer.pull["node_id"] = "other-node"
    elif case == "number":
        peer.pull["number"] = 8
    else:
        peer.pull[case.split("-")[0]]["repo"]["id"] = 999
    with pytest.raises(WorkflowReadError):
        observe(peer)
    assert not any("/git/commits/" in path for _, path, _ in peer.calls)
    assert_cleanup(peer)


@pytest.mark.parametrize("bad_parents", [
    [{"sha": "untrusted-sensitive-sentinel"}, {"sha": HEAD}],
    [{"sha": {"untrusted": "sensitive-sentinel"}}, {"sha": HEAD}],
    [{"sha": BASE}, {"sha": HEAD}, {"sha": "untrusted-sensitive-sentinel"}],
    ["untrusted-sensitive-sentinel", {"sha": HEAD}],
], ids=["invalid-sha", "object-sha", "oversized-list", "nonobject-parent"])
def test_malformed_parent_payload_is_not_retained_in_observation(pem, bad_parents):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-integration")
    peer.merged()
    mutate_at(peer, PREFIX + "/git/commits/" + MERGE, lambda data: data.update(parents=bad_parents))
    result = observe(peer)
    assert result["effect"] == "not_confirmed" and result["merge_sha"] == MERGE
    assert "parents" not in result and "parents" not in peer.reader.observation_snapshot
    assert "sensitive-sentinel" not in json.dumps(result)
    assert_cleanup(peer)


def test_shared_historical_validator_uses_exact_request_and_observed_pull(pem, monkeypatch):
    from agentic_task.github_app import OperatorCommentTarget, require_pull_integration_effect
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-integration")
    peer.merged()
    calls = []
    def actual_validator(expected, result_sha, pull):
        assert type(expected) is OperatorCommentTarget
        calls.append((expected, result_sha, deepcopy(pull)))
        return require_pull_integration_effect(expected, result_sha, pull)
    monkeypatch.setattr("agentic_task.review_workflow_reads.require_pull_integration_effect", actual_validator)
    result = observe(peer)
    assert result["effect"] == "confirmed" and len(calls) == 2
    for expected, result_sha, pull in calls:
        assert (expected.owner, expected.repository, expected.repository_id, expected.repository_node_id,
                expected.pr_number, expected.pr_node_id, expected.head_ref, expected.head_sha,
                expected.base_ref, expected.base_sha) == (
                    "fixture", "repository", 101, "repo-node", 7, "pull-node", "feature", HEAD, "main", BASE)
        assert (expected.app_id, expected.app_node_id, expected.app_slug, expected.installation_id,
                expected.bot_id, expected.bot_node_id) == (20, "coordinator-node", APP, 21, 22, "bot-node")
        assert result_sha == MERGE and pull == peer.pull
    assert_cleanup(peer)


@pytest.mark.parametrize("field", ["numeric-pr-id", "repository-full-name"])
def test_shared_validator_keeps_stricter_independent_readback_identities(pem, field):
    peer = SyntheticWorkflowGitHub(pem, purpose="observe-integration")
    peer.merged()
    reads = 0
    def mutation(method, path, data, headers):
        nonlocal reads
        if path == PULL:
            reads += 1
            if reads == 2:
                if field == "numeric-pr-id":
                    data["id"] = 999
                else:
                    data["head"]["repo"]["full_name"] = "fixture/other"
        return data
    peer.transform = mutation
    with pytest.raises(WorkflowReadError):
        observe(peer)
    assert peer.reader.observation_snapshot["effect"] == "uncertain"
    assert peer.reader.observation_snapshot["merge_sha"] == MERGE
    assert_cleanup(peer)


# Task 0095: the bounded human-approval carrier check restates
# verify_durable_verdict(human_approval=True). Both must decide alike.

HUMAN_URL = "https://github.com/fixture/repository/pull/7#issuecomment-61"


def _human_comment(**changes):
    value = {
        "id": 61, "html_url": HUMAN_URL,
        "url": "https://api.github.com" + PREFIX + "/issues/comments/61",
        "issue_url": "https://api.github.com" + PREFIX + "/issues/7",
        "user": {"login": "TobiasEdman", "type": "User"}, "performed_via_github_app": None,
        "created_at": STAMP, "updated_at": STAMP,
        "body": f"VERDICT PASS fixture/repository#7 head={HEAD} baseRefName=main base={BASE} reviewer=human author=claude",
    }
    value.update(changes)
    return value


def _human_verdict(**changes):
    value = {"decision": "PASS", "work_object": "fixture/repository#7", "head_sha": HEAD,
             "base_ref_name": "main", "base_sha": BASE, "reviewer_runtime": "human",
             "author_runtime": "claude", "durable_ref": HUMAN_URL, "durable_ts": STAMP}
    value.update(changes)
    return value


_LATER = datetime.fromtimestamp(NOW - 5, timezone.utc).isoformat()
_LINE = _human_comment()["body"]
_BLOCK = f"VERDICT BLOCK fixture/repository#7 head={HEAD} baseRefName=main base={BASE} reviewer=human author=claude"
HUMAN_PARITY_CASES = {
    "valid": ({}, {}),
    "edited": ({"updated_at": _LATER}, {}),
    "app-posted": ({"performed_via_github_app": {"id": 20, "slug": APP}}, {}),
    "bot-type": ({"user": {"login": "TobiasEdman", "type": "Bot"}}, {}),
    "non-principal": ({"user": {"login": "someone-else", "type": "User"}}, {}),
    "coordinator": ({"user": actor()}, {}),
    "missing-user": ({"user": None}, {}),
    "other-pr-url": ({"html_url": HUMAN_URL.replace("pull/7", "pull/8")}, {}),
    "other-issue": ({"issue_url": "https://api.github.com" + PREFIX + "/issues/8"}, {}),
    "two-lines": ({"body": _LINE + "\n" + _LINE}, {}),
    "no-line": ({"body": "approved"}, {}),
    "hidden-block": ({"body": _LINE + "\n> " + _BLOCK}, {}),
    "line-other-head": ({"body": _LINE.replace(HEAD, LATER)}, {}),
    "line-other-base": ({"body": _LINE.replace(f"base={BASE}", f"base={LATER}")}, {}),
    "line-runtime-reviewer": ({"body": _LINE.replace("reviewer=human", "reviewer=codex")}, {}),
    "line-other-author": ({"body": _LINE.replace("author=claude", "author=codex")}, {}),
    "stale-timestamp": ({}, {"durable_ts": _LATER}),
    "claimed-runtime-reviewer": ({}, {"reviewer_runtime": "codex"}),
    "claimed-human-author": ({"body": _LINE.replace("author=claude", "author=human")}, {"author_runtime": "human"}),
}


def _decision(check):
    try:
        check()
    except (canonical.ProtocolError, ValueError, TypeError, KeyError, AttributeError):
        return "refused"
    return "accepted"


@pytest.mark.parametrize("name", sorted(HUMAN_PARITY_CASES))
def test_bounded_human_carrier_check_matches_the_canonical_verifier(monkeypatch, name):
    from agentic_task.review_workflow_reads import verify_human_approval_carrier

    comment_changes, verdict_changes = HUMAN_PARITY_CASES[name]
    comment, verdict = _human_comment(**comment_changes), _human_verdict(**verdict_changes)
    fetched = []

    def gh_json(arguments):
        fetched.append(arguments)
        assert arguments == ["api", "repos/fixture/repository/issues/comments/61"]
        return deepcopy(comment)

    monkeypatch.setattr(canonical, "_gh_json", gh_json)
    legacy = _decision(lambda: canonical.verify_durable_verdict(deepcopy(verdict), human_approval=True))
    monkeypatch.setattr(canonical, "_gh_json", lambda _arguments: pytest.fail("bounded check must not use gh"))
    bounded = _decision(lambda: verify_human_approval_carrier(deepcopy(verdict), deepcopy(comment)))
    assert bounded == legacy
    assert bounded == ("accepted" if name == "valid" else "refused")
    assert fetched or legacy == "refused"


def test_bounded_human_carrier_check_binds_the_read_comment_id():
    from agentic_task.review_workflow_reads import verify_human_approval_carrier

    verify_human_approval_carrier(_human_verdict(), _human_comment())
    with pytest.raises(canonical.ProtocolError, match="unreadable human approval comment"):
        verify_human_approval_carrier(_human_verdict(), _human_comment(id=62))
