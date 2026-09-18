"""Claim transport contract with a stateful fake GitHub; no credentials/network."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json

import pytest

from agentic_task.github_app import (
    CLAIM_AUTHORITY_PERMISSIONS,
    BoundedGitHubSender,
    FixedTokenClaimTransport,
    GitHubAppTransport,
    HTTPResponse,
    revoke_claim_authority_token,
)
from agentic_task.github_integration import GitHubError, GitHubTargetMoved


A, B, C = "a" * 40, "b" * 40, "c" * 40
ROOT = "/repos/owner/repo"
REF = ROOT + "/git/ref/heads/agentic-task%2Fclaims%2F0001"
MATCHING = ROOT + "/git/matching-refs/heads/agentic-task%2Fclaims%2F"
PREFIX = "refs/heads/agentic-task/claims/"
NODE = "R_kgDOExample"
NOW = 1_800_000_000.0
TOKEN = "fixed-test-token"
TASK = {
    "id": "0001",
    "subject": "claim transport",
    "status": "pending",
    "created_at": "2026-09-17T00:00:00Z",
}


def expiry(at=NOW + 3600):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def contents(task=TASK):
    raw = json.dumps(task).encode()
    return {
        "type": "file",
        "path": ".agents/tasks/0001.json",
        "encoding": "base64",
        "size": len(raw),
        "sha": hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest(),
        "content": base64.b64encode(raw).decode(),
    }


def ref(sha=A, task_id="0001"):
    return {"ref": PREFIX + task_id, "object": {"type": "commit", "sha": sha}}


class Host:
    def __init__(self, current=None):
        self.now = NOW
        self.current = current
        self.commits = {A, B, C}
        self.calls = []
        self.overrides = {}
        self.lost_response = False
        self.winner = None
        self.ignore_write = False
        self.bad_mutation_id = False

    def __call__(self, method, url, headers, body, timeout, maximum):
        path = url.removeprefix("https://api.github.com")
        body = json.loads(body) if body is not None else None
        self.calls.append((method, path, body, dict(headers), maximum))
        if (method, path) in self.overrides:
            value = self.overrides[method, path]
            if isinstance(value, Exception):
                raise value
            if isinstance(value, HTTPResponse):
                return value
            status, data = value
        elif method == "GET" and path == ROOT:
            status, data = 200, {"id": 123, "node_id": NODE, "full_name": "owner/repo"}
        elif path.startswith(ROOT + "/git/commits/"):
            sha = path.rsplit("/", 1)[1]
            status, data = (
                (200, {"sha": sha, "author": {"name": "codex-agent"}})
                if sha in self.commits
                else (404, {})
            )
        elif method == "GET" and path == REF:
            status, data = (200, ref(self.current)) if self.current else (404, {})
        elif path == MATCHING:
            status, data = 200, [ref(self.current)] if self.current else []
        elif path.startswith(ROOT + "/contents/"):
            status, data = 200, contents()
        elif method == "POST" and path in (ROOT + "/git/refs", "/graphql"):
            if self.winner:
                self.current = self.winner
            if path == "/graphql":
                update = body["variables"]["input"]["refUpdates"][0]
                expected, after = update["beforeOid"], update["afterOid"]
            else:
                expected, after = None, body["sha"]
            if self.current != expected:
                status, data = (
                    (200, {"errors": [{"message": "conflict"}]})
                    if path == "/graphql"
                    else (422, {})
                )
            else:
                if not self.ignore_write:
                    self.current = after
                mutation_id = (
                    "wrong"
                    if self.bad_mutation_id
                    else body.get("variables", {}).get("input", {}).get("clientMutationId")
                )
                status, data = (
                    (200, {"data": {"updateRefs": {"clientMutationId": mutation_id}}})
                    if path == "/graphql"
                    else (201, ref(after))
                )
                if self.lost_response:
                    raise TimeoutError("sensitive underlying diagnostic")
        else:
            raise AssertionError(f"Unexpected endpoint: {method} {path}")
        return HTTPResponse(status, {}, json.dumps(data).encode(), url)

    @property
    def writes(self):
        return [c for c in self.calls if c[0] == "POST"]


def transport(host, **overrides):
    kwargs = dict(
        owner="owner",
        repository="repo",
        repository_id=123,
        repository_node_id=NODE,
        token=TOKEN,
        expires_at=expiry(),
        sender=host,
        clock=lambda: host.now,
    )
    return FixedTokenClaimTransport(**(kwargs | overrides))


@pytest.mark.parametrize("current", [None, A])
def test_create_and_exact_cas_with_readback_and_restart_replay(current):
    host = Host(current)
    client = transport(host)

    def publish():
        return (
            client.create_claim_ref("0001", B)
            if current is None
            else client.compare_and_swap_claim_ref("0001", A, B)
        )

    assert publish() == B
    assert host.current == B and len(host.writes) == 1
    call = host.writes[0]
    if current is None:
        assert call[:3] == ("POST", ROOT + "/git/refs", {"ref": PREFIX + "0001", "sha": B})
    else:
        assert set(call[2]) == {"query", "variables"}
        assert call[2]["query"] == (
            "mutation AgenticClaimRef($input:UpdateRefsInput!){updateRefs(input:$input){clientMutationId}}"
        )
        item = call[2]["variables"]["input"]
        assert item["repositoryId"] == NODE
        assert item["refUpdates"] == [
            {"name": PREFIX + "0001", "beforeOid": A, "afterOid": B, "force": False}
        ]
        assert A in item["clientMutationId"] and B in item["clientMutationId"]
    assert host.calls[-1][1] == REF
    assert publish() == B and len(host.writes) == 1
    assert all(c[3]["Authorization"] == "Bearer " + TOKEN for c in host.calls)
    assert all(c[4] == 256 * 1024 for c in host.calls)
    assert not hasattr(client, "_installation_credentials")
    assert not hasattr(client, "_private_key_pem")


@pytest.mark.parametrize("current", [None, A])
def test_lost_write_response_is_recovered_by_readback_only(current):
    host = Host(current)
    host.lost_response = True
    client = transport(host)
    result = (
        client.create_claim_ref("0001", B)
        if current is None
        else client.compare_and_swap_claim_ref("0001", A, B)
    )
    assert result == B and len(host.writes) == 1


@pytest.mark.parametrize("current", [None, A])
def test_concurrent_winner_is_reported_without_retry_or_overwrite(current):
    host = Host(current)
    host.winner = C
    client = transport(host)
    with pytest.raises(GitHubTargetMoved) as error:
        if current is None:
            client.create_claim_ref("0001", B)
        else:
            client.compare_and_swap_claim_ref("0001", A, B)
    assert error.value.observed_target_sha == C
    assert host.current == C and len(host.writes) == 1


def test_existing_winner_and_missing_remote_commit_stop_before_write():
    host = Host(C)
    client = transport(host)
    with pytest.raises(GitHubTargetMoved):
        client.create_claim_ref("0001", B)
    assert not host.writes
    host.commits.remove(B)
    with pytest.raises(GitHubError, match="not_found"):
        client.create_claim_ref("0001", B)
    assert not host.writes


@pytest.mark.parametrize("current", [None, A])
def test_success_response_without_confirming_ref_is_not_success(current):
    host = Host(current)
    host.ignore_write = True
    client = transport(host)
    with pytest.raises(GitHubError, match="unexpected_claim_sha"):
        if current is None:
            client.create_claim_ref("0001", B)
        else:
            client.compare_and_swap_claim_ref("0001", A, B)
    assert len(host.writes) == 1


@pytest.mark.parametrize("moved", [False, True])
def test_client_mutation_id_mismatch_is_resolved_by_readback(moved):
    host = Host(A)
    host.bad_mutation_id = True
    host.ignore_write = not moved
    if moved:
        assert transport(host).compare_and_swap_claim_ref("0001", A, B) == B
    else:
        with pytest.raises(GitHubError, match="invalid_git_host_response"):
            transport(host).compare_and_swap_claim_ref("0001", A, B)
    assert len(host.writes) == 1 and host.calls[-1][1] == REF


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/repos/other/repo" + REF.removeprefix(ROOT), None),
        ("GET", ROOT + "/git/ref/heads/main", None),
        ("GET", ROOT + "/git/ref/heads/agentic-task%252Fclaims%252F0001", None),
        ("GET", REF + "?extra=1", None),
        ("GET", REF + "/../0002", None),
        ("GET", REF.replace("0001", "00010"), None),
        ("GET", REF.replace("%2F", "/"), None),
        ("GET", "https://api.github.com" + REF, None),
        ("GET", ROOT, None),
        ("GET", MATCHING + "?page=2", None),
        ("GET", ROOT + "/git/commits/" + "a" * 64, None),
        ("GET", ROOT + "/contents/.agents/tasks/0001.json?ref=main", None),
        ("GET", ROOT + "/contents/.agents/tasks/0001.json?ref=" + "a" * 64, None),
        ("GET", ROOT + "/contents/.agents/agent-governance.json?ref=" + A, None),
        ("GET", ROOT + "/branches/main", None),
        ("GET", ROOT + "/branches/main/protection", None),
        ("GET", ROOT + "/pulls/1", None),
        ("GET", ROOT + "/issues/comments/1", None),
        ("GET", ROOT + "/commits/" + A + "/check-runs?per_page=100", None),
        ("GET", ROOT + "/compare/" + A + "..." + B, None),
        ("POST", ROOT + "/merges", {}),
        ("DELETE", ROOT + "/git/refs/heads/agentic-integration%2Fx", None),
        ("GET", REF, {}),
        ("PATCH", ROOT + "/git/refs/heads/agentic-task%2Fclaims%2F0001", {"sha": B}),
        ("DELETE", REF, None),
        ("DELETE", "/installation/token", None),
        ("POST", "/app/installations/1/access_tokens", {}),
        ("POST", "/graphql", {"query": "mutation{anything}"}),
        ("POST", ROOT + "/git/refs", {"ref": "refs/heads/main", "sha": B}),
        ("POST", ROOT + "/git/refs", {"ref": PREFIX + "0001", "sha": B, "force": True}),
        ("POST", ROOT + "/pulls", {}),
        ("POST", ROOT + "/issues/1/comments", {"body": "oops"}),
        ("POST", ROOT + "/statuses/" + A, {"state": "success"}),
        ("POST", ROOT + "/check-runs", {}),
        ("POST", ROOT + "/git/commits", {}),
    ],
)
def test_denied_requests_never_reach_network(method, path, body):
    host = Host()
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport(host).request(method, path, body=body)
    assert host.calls == []


def test_generic_create_also_checks_existence_and_confirms_readback():
    host = Host()
    client = transport(host)
    assert client.request(
        "POST", ROOT + "/git/refs", body={"ref": PREFIX + "0001", "sha": B}
    ) == ref(B)
    assert host.calls[0][1] == ROOT
    assert host.calls[1][1] == ROOT + "/git/commits/" + B
    assert host.calls[-1][1] == REF


@pytest.mark.parametrize(
    "kwargs",
    [
        {"owner": ".."},
        {"repository": "../other"},
        {"repository_id": True},
        {"repository_id": 0},
        {"repository_node_id": "bad\nnode"},
        {"token": "bad\nAuthorization: value"},
        {"token": ""},
        {"expires_at": "bad"},
        {"expires_at": "2026-09-17T00:00:00"},
        {"expires_at": expiry(NOW)},
        {"expires_at": expiry(NOW + 7200)},
    ],
)
def test_invalid_credential_envelope_is_rejected_without_network(kwargs):
    host = Host()
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport(host, **kwargs)
    assert host.calls == []


def test_expiry_and_revocation_never_refresh_or_mint():
    host = Host(A)
    client = transport(host)
    host.now += 3600
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        client.read_claim_ref("0001")
    assert not host.calls
    host.now = NOW
    host.overrides["GET", REF] = (401, {"message": TOKEN})
    with pytest.raises(GitHubError, match="github_authentication_failed") as e:
        client.read_claim_ref("0001")
    assert TOKEN not in str(e.value) and len(host.calls) == 2


def test_bounded_enumeration_and_object_only_generic_reader():
    host = Host(A)
    client = transport(host)
    assert client.list_claim_refs() == {"0001": A}
    with pytest.raises(GitHubError, match="invalid_git_host_response"):
        client.request("GET", MATCHING)


@pytest.mark.parametrize(
    "value",
    [
        {},
        [ref(A), ref(A)],
        [{"ref": "refs/heads/main", "object": {"sha": A, "type": "commit"}}],
        [ref("bad")],
        [{"ref": PREFIX + "0001", "object": {"sha": A, "type": "tag"}}],
        [ref(A, f"{i:04d}") for i in range(257)],
    ],
)
def test_malformed_or_overflow_enumeration_fails_closed(value):
    host = Host()
    host.overrides["GET", MATCHING] = (200, value)
    with pytest.raises(GitHubError, match="invalid_git_host_response"):
        transport(host).list_claim_refs()


def test_task_content_is_schema_validated_and_blob_bound():
    host = Host()
    client = transport(host)
    assert client.read_task("0001", A) == TASK
    assert host.calls[-1][1].endswith("?ref=" + A)
    assert client.request("GET", ROOT + "/contents/.agents/tasks/0001.json?ref=" + A) == contents()


@pytest.mark.parametrize(
    "change",
    [
        {"type": "symlink"},
        {"size": True},
        {"size": 65537},
        {"size": 1},
        {"encoding": "none"},
        {"path": ".agents/tasks/0002.json"},
        {"sha": A},
        {"content": "invalid*base64"},
        {"content": "="},
        contents(TASK | {"id": "0002"}),
        contents(TASK | {"status": "nonsense"}),
    ],
)
def test_bad_task_response_is_rejected_in_dedicated_and_generic_reads(change):
    host = Host()
    path = ROOT + "/contents/.agents/tasks/0001.json?ref=" + A
    host.overrides["GET", path] = (200, contents() | change)
    client = transport(host)
    for call in (lambda: client.read_task("0001", A), lambda: client.request("GET", path)):
        with pytest.raises(GitHubError, match="invalid_git_host_response"):
            call()


@pytest.mark.parametrize(
    "response,code",
    [
        (HTTPResponse(200, {}, b"{}", "https://evil.invalid"), "github_redirect_denied"),
        (
            HTTPResponse(302, {}, b"secret", "https://api.github.com" + REF),
            "github_redirect_denied",
        ),
        (
            HTTPResponse(200, {}, b"x" * (256 * 1024 + 1), "https://api.github.com" + REF),
            "github_response_too_large",
        ),
        (
            HTTPResponse(200, {}, b"not-json", "https://api.github.com" + REF),
            "invalid_git_host_response",
        ),
        (HTTPResponse(200, {}, b"[]", "https://api.github.com" + REF), "invalid_git_host_response"),
        (TimeoutError(TOKEN), "github_transport_failed"),
    ],
)
def test_envelope_limits_redirects_and_errors_are_redacted(response, code):
    host = Host()
    host.overrides["GET", REF] = response
    with pytest.raises(GitHubError, match=code) as error:
        transport(host).read_claim_ref("0001")
    assert TOKEN not in str(error.value) and TOKEN not in str(error.value.details)


class OperatorHost(Host):
    def __init__(self):
        super().__init__()
        self.permissions = dict(CLAIM_AUTHORITY_PERMISSIONS)
        self.bound_id = 123

    def __call__(self, method, url, headers, body, timeout, maximum):
        path = url.removeprefix("https://api.github.com")
        payload = json.loads(body) if body else None
        self.calls.append((method, path, payload, dict(headers), maximum))
        if path == "/app/installations/23/access_tokens":
            value = {
                "token": TOKEN,
                "expires_at": expiry(),
                "permissions": self.permissions,
                "repositories": [{"id": 123, "node_id": NODE}],
                "repository_selection": "selected",
            }
        elif path == ROOT:
            value = {"id": self.bound_id, "node_id": NODE, "full_name": "owner/repo"}
        elif (method, path) == ("DELETE", "/installation/token"):
            return HTTPResponse(204, {}, b"", url)
        else:
            raise AssertionError((method, path))
        return HTTPResponse(200, {}, json.dumps(value).encode(), url)


def operator(host, profile="claim-authority"):
    return GitHubAppTransport(
        owner="owner",
        repository="repo",
        repository_id=123,
        protected_branch="main",
        app_id=17,
        installation_id=23,
        private_key_pem="fake-key",
        sender=host,
        jwt_encoder=lambda *args: "fake-jwt",
        clock=lambda: host.now,
        access_profile=profile,
    )


def test_parent_mints_only_exact_claim_permissions_and_binds_repository_then_revokes():
    host = OperatorHost()
    parent = operator(host)
    envelope = parent.mint_claim_authority_token()
    assert envelope == {
        "token": TOKEN,
        "repository_id": 123,
        "repository_node_id": NODE,
        "app_id": 17,
        "expires_at": expiry().replace("+00:00", "Z"),
    }
    assert host.calls[0][2] == {
        "repository_ids": [123],
        "permissions": {"contents": "write", "metadata": "read"},
    }
    assert host.calls[1][1] == ROOT
    parent.revoke_claim_authority_token(envelope["token"])
    assert host.calls[-1][:2] == ("DELETE", "/installation/token")
    assert parent._cached_token is None
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        parent.request("GET", REF)


def test_parent_repository_mismatch_revokes_before_export():
    host = OperatorHost()
    host.bound_id = 999
    with pytest.raises(GitHubError, match="installation_token_repository_mismatch"):
        operator(host).mint_claim_authority_token()
    assert host.calls[-1][:2] == ("DELETE", "/installation/token")


def test_parent_refuses_permission_escalation():
    host = OperatorHost()
    host.permissions["issues"] = "write"
    with pytest.raises(GitHubError, match="installation_token_permission_mismatch"):
        operator(host).mint_claim_authority_token()
    assert host.calls[-1][:2] == ("DELETE", "/installation/token")


@pytest.mark.parametrize(
    "profile",
    ["integration", "policy-verifier", "coordination-author", "effect-comment", "merge-observer"],
)
def test_other_profiles_cannot_export_or_revoke_claim_tokens(profile):
    host = OperatorHost()
    parent = operator(host, profile)
    for call in (
        parent.mint_claim_authority_token,
        lambda: parent.revoke_claim_authority_token(TOKEN),
    ):
        with pytest.raises(GitHubError, match="github_request_not_allowed"):
            call()
    assert host.calls == []


def test_standalone_operator_revoke_needs_no_private_key_or_mint():
    host = OperatorHost()
    revoke_claim_authority_token(TOKEN, sender=host)
    assert len(host.calls) == 1
    assert host.calls[0][:2] == ("DELETE", "/installation/token")
    assert host.calls[0][3]["Authorization"] == "Bearer " + TOKEN


@pytest.mark.parametrize("method", ["create", "cas"])
@pytest.mark.parametrize(
    "task_id,after", [("../main", B), ("10000", B), ("0001", "bad"), ("0001", "b" * 64)]
)
def test_invalid_publish_arguments_never_read_or_write(method, task_id, after):
    host = Host(A)
    client = transport(host)
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        if method == "create":
            client.create_claim_ref(task_id, after)
        else:
            client.compare_and_swap_claim_ref(task_id, A, after)
    assert host.calls == []


@pytest.mark.parametrize("before,after", [(A, A), (None, B), ("bad", B)])
def test_cas_requires_distinct_concrete_before_sha(before, after):
    host = Host(A)
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        transport(host).compare_and_swap_claim_ref("0001", before, after)
    assert host.calls == []


@pytest.mark.parametrize("current", [None, A])
def test_failed_mutation_with_unchanged_ref_is_not_retried(current):
    host = Host(current)
    path = ROOT + "/git/refs" if current is None else "/graphql"
    host.overrides["POST", path] = TimeoutError("response was lost")
    with pytest.raises(GitHubError, match="github_transport_failed"):
        if current is None:
            transport(host).create_claim_ref("0001", B)
        else:
            transport(host).compare_and_swap_claim_ref("0001", A, B)
    assert host.current == current and len(host.writes) == 1
    assert host.calls[-1][1] == REF


@pytest.mark.parametrize(
    "value",
    [ref(A, "0002"), ref("bad"), {"ref": PREFIX + "0001", "object": {"type": "tag", "sha": A}}],
)
def test_malformed_authority_blocks_publication(value):
    host = Host(A)
    host.overrides["GET", REF] = (200, value)
    with pytest.raises(GitHubError, match="invalid_git_host_response"):
        transport(host).compare_and_swap_claim_ref("0001", A, B)
    assert not host.writes


def test_target_commit_response_must_match_requested_sha():
    host = Host()
    host.overrides["GET", ROOT + "/git/commits/" + B] = (200, {"sha": C})
    with pytest.raises(GitHubError, match="invalid_git_host_response"):
        transport(host).create_claim_ref("0001", B)
    assert not host.writes


def test_parent_accepts_case_insensitive_github_name_but_still_binds_ids():
    class MixedCaseHost(OperatorHost):
        def __call__(self, *args):
            response = super().__call__(*args)
            if self.calls[-1][1] == ROOT:
                value = json.loads(response.body)
                value["full_name"] = "Owner/Repo"
                return HTTPResponse(
                    response.status, response.headers, json.dumps(value).encode(), response.url
                )
            return response

    assert operator(MixedCaseHost()).mint_claim_authority_token()["repository_id"] == 123


def test_exact_ref_enumeration_accepts_limit_without_truncation():
    host = Host()
    host.overrides["GET", MATCHING] = (200, [ref(A, f"{i:04d}") for i in range(256)])
    assert len(transport(host).list_claim_refs()) == 256


@pytest.mark.parametrize("layer", ["envelope", "task"])
def test_deeply_nested_json_is_a_redacted_protocol_error(layer):
    host = Host()
    deeply_nested = b'{"id":"0001","extra":' + b"[" * 10000 + b"0" + b"]" * 10000 + b"}"
    if layer == "envelope":
        host.overrides["GET", REF] = HTTPResponse(
            200, {}, deeply_nested, "https://api.github.com" + REF
        )

        def call():
            return transport(host).read_claim_ref("0001")
    else:
        value = contents()
        value.update(
            size=len(deeply_nested),
            content=base64.b64encode(deeply_nested).decode(),
            sha=hashlib.sha1(f"blob {len(deeply_nested)}\0".encode() + deeply_nested).hexdigest(),
        )
        host.overrides["GET", ROOT + "/contents/.agents/tasks/0001.json?ref=" + A] = (200, value)

        def call():
            return transport(host).read_task("0001", A)

    with pytest.raises(GitHubError, match="invalid_git_host_response"):
        call()


def test_oversized_integer_json_is_a_redacted_protocol_error():
    host = Host()
    raw = b'{"value":' + b"1" * 10000 + b"}"
    host.overrides["GET", REF] = HTTPResponse(200, {}, raw, "https://api.github.com" + REF)
    with pytest.raises(GitHubError, match="invalid_git_host_response"):
        transport(host).read_claim_ref("0001")


@pytest.mark.parametrize("mode", ["extensions", "oversize", "redirect", "invalid-json"])
@pytest.mark.parametrize("current", [None, A])
@pytest.mark.parametrize("moved", [False, True])
def test_post_send_envelope_errors_always_read_back_once(mode, current, moved):
    class AmbiguousHost(Host):
        def __call__(self, *args):
            response = super().__call__(*args)
            if args[0] != "POST":
                return response
            if mode == "extensions":
                if current is None:
                    return HTTPResponse(200, {}, b"[]", response.url)
                value = json.loads(response.body)
                value["extensions"] = {"additive": True}
                return HTTPResponse(200, {}, json.dumps(value).encode(), response.url)
            if mode == "oversize":
                return HTTPResponse(200, {}, b"x" * (256 * 1024 + 1), response.url)
            if mode == "redirect":
                return HTTPResponse(302, {}, b"", response.url)
            return HTTPResponse(200, {}, b"not-json", response.url)

    host = AmbiguousHost(current)
    host.ignore_write = not moved
    client = transport(host)

    def publish():
        return (
            client.create_claim_ref("0001", B)
            if current is None
            else client.compare_and_swap_claim_ref("0001", A, B)
        )

    if moved:
        assert publish() == B
    else:
        code = {"oversize": "github_response_too_large", "redirect": "github_redirect_denied"}.get(
            mode, "invalid_git_host_response"
        )
        with pytest.raises(GitHubError, match=code):
            publish()
    assert host.current == (B if moved else current)
    assert len(host.writes) == 1 and host.calls[-1][1] == REF


@pytest.mark.parametrize("operation", ["read", "list", "commit", "task", "create", "cas"])
@pytest.mark.parametrize(
    "response",
    [
        (200, {"id": 999, "node_id": NODE, "full_name": "owner/repo"}),
        (200, {"id": 123, "node_id": "R_other", "full_name": "owner/repo"}),
        (200, {"id": 123, "node_id": NODE, "full_name": "other/repo"}),
        (404, {}),
    ],
)
def test_every_operation_rejects_repository_mismatch_before_claim_io(operation, response):
    host = Host(A)
    host.overrides["GET", ROOT] = response
    client = transport(host)
    calls = {
        "read": lambda: client.read_claim_ref("0001"),
        "list": client.list_claim_refs,
        "commit": lambda: client.read_commit(A),
        "task": lambda: client.read_task("0001", A),
        "create": lambda: client.create_claim_ref("0001", B),
        "cas": lambda: client.compare_and_swap_claim_ref("0001", A, B),
    }
    with pytest.raises(GitHubError, match="github_claim_repository_mismatch"):
        calls[operation]()
    assert [(c[0], c[1]) for c in host.calls] == [("GET", ROOT)]


def test_changed_remote_name_cannot_use_other_repository_with_verified_id():
    host = Host(A)
    host.overrides["GET", "/repos/attacker/evil"] = (
        200,
        {"id": 999, "node_id": "R_evil", "full_name": "attacker/evil"},
    )
    client = transport(host, owner="attacker", repository="evil")
    with pytest.raises(GitHubError, match="github_claim_repository_mismatch"):
        client.read_claim_ref("0001")
    assert [(c[0], c[1]) for c in host.calls] == [("GET", "/repos/attacker/evil")]


def test_repository_binding_is_lazy_cached_only_on_success_and_case_insensitive():
    host = Host(A)
    host.overrides["GET", ROOT] = (200, {"id": 999, "node_id": NODE, "full_name": "owner/repo"})
    client = transport(host)
    assert host.calls == []
    with pytest.raises(GitHubError, match="github_claim_repository_mismatch"):
        client.read_claim_ref("0001")
    host.overrides["GET", ROOT] = (200, {"id": 123, "node_id": NODE, "full_name": "Owner/Repo"})
    assert client.read_claim_ref("0001") == A
    assert client.read_claim_ref("0001") == A
    assert [c[1] for c in host.calls] == [ROOT, ROOT, REF, REF]


def test_non_task_siblings_are_skipped_but_malformed_objects_are_rejected():
    host = Host(A)
    host.overrides["GET", MATCHING] = (200, [ref(A), ref(B, "0002-wip"), ref(C, "10000")])
    assert transport(host).list_claim_refs() == {"0001": A}
    host.overrides["GET", MATCHING] = (200, [ref("bad", "0002-wip")])
    with pytest.raises(GitHubError, match="invalid_git_host_response"):
        transport(host).list_claim_refs()


def test_claim_authority_parent_defaults_to_bounded_sender():
    client = GitHubAppTransport(
        owner="owner",
        repository="repo",
        repository_id=123,
        protected_branch="main",
        app_id=17,
        installation_id=23,
        private_key_pem="fake-key",
        access_profile="claim-authority",
    )
    try:
        assert isinstance(client._sender, BoundedGitHubSender)
    finally:
        client.close()
