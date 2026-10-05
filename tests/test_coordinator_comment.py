from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timezone
import json

import pytest

from agentic_task import coordinator_comment as command
from agentic_task.github_app import (
    GITHUB_API_ORIGIN, HTTPResponse, OPERATOR_COMMENT_PERMISSIONS,
    OperatorCommentTarget, OperatorCommentTransport,
)
from agentic_task.github_integration import GitHubError

NOW = 1_790_000_000.0
TOKEN = "ghs_test-secret-not-for-output"
KEY = b"test-private-key-not-for-output"
BODY = "VERDICT PASS owner/repo#41 head=" + "a" * 40 + "\n"


def target() -> OperatorCommentTarget:
    return OperatorCommentTarget(
        owner="owner", repository="repo", repository_id=123, repository_node_id="REPO_123",
        pr_number=41, pr_node_id="PR_041", head_ref="agent/te/codex/comment",
        head_sha="a" * 40, base_ref="main", base_sha="b" * 40,
        app_id=17, app_node_id="APP_017", app_slug="coordinator", installation_id=23,
        bot_id=29, bot_node_id="BOT_029",
    )


class Sender:
    def __init__(self):
        self.calls = []
        self.overrides = {}
        t = target()
        self.app = {"id": t.app_id, "node_id": t.app_node_id, "slug": t.app_slug}
        self.bot = {"id": t.bot_id, "node_id": t.bot_node_id, "login": t.bot_login, "type": "Bot"}
        self.repo = {"id": t.repository_id, "node_id": t.repository_node_id, "full_name": "owner/repo"}
        self.pr = {"number": t.pr_number, "node_id": t.pr_node_id, "state": "open", "merged": False,
                   "head": {"ref": t.head_ref, "sha": t.head_sha, "repo": self.repo.copy()},
                   "base": {"ref": t.base_ref, "sha": "c" * 40, "repo": self.repo.copy()}}
        self.ref = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": t.base_sha}}
        self.envelope = {
            "token": TOKEN,
            "expires_at": datetime.fromtimestamp(NOW + 3600, timezone.utc).isoformat(),
            "permissions": dict(OPERATOR_COMMENT_PERMISSIONS),
            "repositories": [self.repo.copy()], "repository_selection": "selected",
        }
        self.artifact = {
            "id": 99, "node_id": "COMMENT_099", "body": BODY,
            "url": GITHUB_API_ORIGIN + "/repos/owner/repo/issues/comments/99",
            "html_url": "https://github.com/owner/repo/pull/41#issuecomment-99",
            "issue_url": GITHUB_API_ORIGIN + "/repos/owner/repo/issues/41",
            "user": self.bot.copy(), "performed_via_github_app": self.app.copy(),
        }

    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        path = url.removeprefix(GITHUB_API_ORIGIN)
        self.calls.append((method, path, json.loads(body) if body else None))
        routes = {
            ("GET", "/app"): self.app,
            ("GET", "/app/installations/23"): {
                "id": 23, "app_id": 17, "app_slug": "coordinator", "suspended_at": None,
            },
            ("POST", "/app/installations/23/access_tokens"): self.envelope,
            ("GET", "/users/coordinator%5Bbot%5D"): self.bot,
            ("GET", "/repos/owner/repo"): self.repo,
            ("GET", "/repos/owner/repo/pulls/41"): self.pr,
            ("GET", "/repos/owner/repo/git/ref/heads/main"): self.ref,
            ("POST", "/repos/owner/repo/issues/41/comments"): self.artifact,
            ("GET", "/repos/owner/repo/issues/comments/99"): self.artifact,
            ("DELETE", "/installation/token"): {},
        }
        value = self.overrides.get((method, path), routes[(method, path)])
        if isinstance(value, Exception):
            raise value
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        return HTTPResponse(200, {}, data, url)

    @property
    def posts(self):
        return [call for call in self.calls if call[0] == "POST" and call[1].endswith("/comments")]


def transport(sender):
    return OperatorCommentTransport(target(), BODY, private_key_pem=KEY, sender=sender,
                                    jwt_encoder=lambda *_: "jwt-test-secret", clock=lambda: NOW)


def run(sender, monkeypatch, operation="publish"):
    monkeypatch.setattr(command, "_inputs", lambda _values: (target(), BODY, KEY))
    monkeypatch.setattr(command, "require_verified_repo", lambda repo: repo)
    instance = transport(sender)
    monkeypatch.setattr(command, "OperatorCommentTransport", lambda *_a, **_kw: instance)
    return command.run({"operation": operation, "--repo": "/repo",
                        "--intent-sha256": "d" * 64, "--comment-id": "99"})


def test_exact_publication_reads_live_base_and_readback_then_revokes(monkeypatch):
    sender = Sender()
    code, receipt = run(sender, monkeypatch)
    assert code == 0 and receipt["publication"] == "confirmed"
    assert receipt["comment"]["tuple_current"] is True
    assert receipt["cleanup"] == "completed"
    assert sender.posts == [("POST", "/repos/owner/repo/issues/41/comments", {"body": BODY})]
    mint = next(call for call in sender.calls if call[1].endswith("access_tokens"))
    assert mint[2] == {"repository_ids": [123], "permissions": {
        "contents": "read", "issues": "write", "metadata": "read", "pull_requests": "write",
    }}
    assert sender.calls[-1][:2] == ("DELETE", "/installation/token")
    assert TOKEN not in json.dumps(receipt) and KEY.decode() not in json.dumps(receipt)


@pytest.mark.parametrize("path,field,value", [
    ("app", "id", 18), ("app", "node_id", "WRONG_NODE"), ("app", "slug", "another"),
    ("bot", "id", 30), ("bot", "login", "another[bot]"), ("bot", "type", "User"),
    ("repo", "id", 124), ("repo", "full_name", "another/repo"),
    ("pr", "number", 42), ("pr", "node_id", "WRONG_PR"),
    ("pr", "state", "closed"), ("pr", "merged", True),
    ("pr", "head", None), ("pr", "base", {}),
    ("ref", "ref", "refs/heads/other"), ("ref", "object", {"type": "tag", "sha": "b" * 40}),
])
def test_wrong_authenticated_target_or_publisher_never_posts(path, field, value, monkeypatch):
    sender = Sender()
    getattr(sender, path)[field] = value
    code, receipt = run(sender, monkeypatch)
    assert code == 1 and receipt["publication"] == "not_attempted"
    assert sender.posts == []


@pytest.mark.parametrize("change", ["head", "head_ref", "base", "base_ref", "fork"])
def test_current_tuple_checks_are_discriminating(change, monkeypatch):
    sender = Sender()
    if change == "head":
        sender.pr["head"]["sha"] = "d" * 40
    elif change == "head_ref":
        sender.pr["head"]["ref"] = "different"
    elif change == "base":
        sender.ref["object"]["sha"] = "d" * 40
    elif change == "base_ref":
        sender.pr["base"]["ref"] = "different"
    else:
        sender.pr["head"]["repo"]["id"] = 999
    code, receipt = run(sender, monkeypatch)
    assert code == 1 and receipt["publication"] == "not_attempted" and not sender.posts


@pytest.mark.parametrize("mutation", ["permissions", "pr_read_only", "repository", "node", "expiry"])
def test_rejected_issued_token_is_revoked(mutation, monkeypatch):
    sender = Sender()
    if mutation == "permissions":
        sender.envelope["permissions"]["contents"] = "write"
    elif mutation == "pr_read_only":
        sender.envelope["permissions"]["pull_requests"] = "read"
    elif mutation == "repository":
        sender.envelope["repositories"].append(sender.repo.copy())
    elif mutation == "node":
        sender.envelope["repositories"][0]["node_id"] = "WRONG_NODE"
    else:
        sender.envelope["expires_at"] = "yesterday"
    code, receipt = run(sender, monkeypatch)
    assert code == 1 and receipt["publication"] == "not_attempted" and not sender.posts
    assert sender.calls[-1][:2] == ("DELETE", "/installation/token")
    assert receipt["cleanup"] == "completed"


@pytest.mark.parametrize("response", [b"{broken", TimeoutError(TOKEN), {}])
def test_lost_or_malformed_post_stays_uncertain_without_retry(response, monkeypatch):
    sender = Sender()
    sender.overrides[("POST", "/repos/owner/repo/issues/41/comments")] = response
    code, receipt = run(sender, monkeypatch)
    assert code == 1 and receipt["publication"] == "uncertain"
    assert len(sender.posts) == 1 and receipt["cleanup"] == "completed"
    assert TOKEN not in json.dumps(receipt)


@pytest.mark.parametrize("field,value", [
    ("body", "altered"), ("node_id", None), ("issue_url", "https://api.github.com/other"),
    ("html_url", "https://example.invalid"), ("performed_via_github_app", None),
    ("user", {"id": 29, "node_id": "BOT_029", "login": "coordinator[bot]", "type": "User"}),
])
def test_bad_readback_cannot_confirm_publication(field, value, monkeypatch):
    sender = Sender()
    altered = sender.artifact.copy()
    altered[field] = value
    sender.overrides[("GET", "/repos/owner/repo/issues/comments/99")] = altered
    code, receipt = run(sender, monkeypatch)
    assert code == 1 and receipt["publication"] == "uncertain" and len(sender.posts) == 1
    assert receipt["observed_comment_id"] == 99


@pytest.mark.parametrize("error,expected", [
    (TimeoutError(TOKEN), "uncertain"),
    (GitHubError("github_permission_denied"), "failed"),
])
def test_cleanup_failure_preserves_confirmed_publication(monkeypatch, error, expected):
    sender = Sender()
    sender.overrides[("DELETE", "/installation/token")] = error
    code, receipt = run(sender, monkeypatch)
    assert code == 1 and receipt["publication"] == "confirmed"
    assert receipt["cleanup"] == expected and receipt["comment"]["id"] == 99
    assert len(sender.posts) == 1 and TOKEN not in json.dumps(receipt)


def test_bad_readback_id_preserves_the_validated_post_id(monkeypatch):
    sender = Sender()
    wrong = sender.artifact.copy()
    wrong["id"] = 100
    sender.overrides[("GET", "/repos/owner/repo/issues/comments/99")] = wrong
    code, receipt = run(sender, monkeypatch)
    assert code == 1 and receipt["publication"] == "uncertain"
    assert receipt["observed_comment_id"] == 99
    assert len(sender.posts) == 1 and receipt["cleanup"] == "completed"


def test_lost_mint_response_cannot_claim_cleanup_completed(monkeypatch):
    sender = Sender()
    sender.overrides[("POST", "/app/installations/23/access_tokens")] = TimeoutError(TOKEN)
    code, receipt = run(sender, monkeypatch)
    assert code == 1 and receipt["publication"] == "not_attempted"
    assert receipt["cleanup"] == "uncertain" and sender.posts == []
    assert TOKEN not in json.dumps(receipt)


def test_observation_after_head_moves_is_read_only_and_reports_stale_tuple(monkeypatch):
    sender = Sender()
    sender.pr["head"]["sha"] = "d" * 40
    code, receipt = run(sender, monkeypatch, "observe")
    assert code == 0 and receipt["publication"] == "confirmed"
    assert receipt["comment"]["tuple_current"] is False and sender.posts == []


def test_observe_rejects_another_internally_consistent_comment(monkeypatch):
    sender = Sender()
    wrong = sender.artifact.copy()
    wrong.update({
        "id": 100, "node_id": "COMMENT_100",
        "url": GITHUB_API_ORIGIN + "/repos/owner/repo/issues/comments/100",
        "html_url": "https://github.com/owner/repo/pull/41#issuecomment-100",
    })
    sender.overrides[("GET", "/repos/owner/repo/issues/comments/99")] = wrong
    client = transport(sender)
    try:
        client.open_publisher()
        with pytest.raises(GitHubError, match="operator_comment_readback_mismatch"):
            client.observe(99)
        assert sender.posts == []
        assert any(call[:2] == ("GET", "/repos/owner/repo/issues/comments/99")
                   for call in sender.calls)
    finally:
        client.close_publisher()


@pytest.mark.parametrize("path", [
    "/repos/owner/other", "/repos/owner/repo/pulls/42",
    "/repos/owner/repo/issues/comments/99?extra=1", "/repos/owner/repo/git/ref/heads/other",
    "/users/another%5Bbot%5D", "/app/installations/23/access_tokens",
])
def test_operator_get_refuses_other_paths_before_the_sender(path, monkeypatch):
    sender = Sender()
    client = transport(sender)
    try:
        client.open_publisher()
        calls = []

        def permissive_sender(*args, **kwargs):
            calls.append(args)
            return {"unexpected": "request"}

        # A permissive downstream makes this a test of the allowlist itself,
        # not of the fixture's lack of a route or an unavailable credential.
        monkeypatch.setattr(client, "_send_json", permissive_sender)
        with pytest.raises(GitHubError, match="github_request_not_allowed"):
            client._operator_get(path)
        assert calls == []
    finally:
        client.close_publisher()


@pytest.mark.parametrize("field,value", [
    ("suspended_at", "2026-09-24T00:00:00Z"),
    ("id", 24), ("app_id", 18), ("app_slug", "other-coordinator"),
])
def test_wrong_installation_values_refuse_before_token_mint(field, value):
    sender = Sender()
    installation = {"id": 23, "app_id": 17, "app_slug": "coordinator", "suspended_at": None}
    installation[field] = value
    sender.overrides[("GET", "/app/installations/23")] = installation
    client = transport(sender)
    with pytest.raises(GitHubError, match="operator_comment_installation_mismatch"):
        client.open_publisher()
    assert not any(call[0] == "POST" for call in sender.calls)


@pytest.mark.parametrize("field,value", [
    ("id", 18), ("node_id", "APP_OTHER"), ("slug", "other-coordinator"),
])
def test_other_app_readback_cannot_confirm_even_with_valid_types(field, value, monkeypatch):
    sender = Sender()
    wrong = sender.artifact.copy()
    wrong["performed_via_github_app"] = sender.app | {field: value}
    sender.overrides[("GET", "/repos/owner/repo/issues/comments/99")] = wrong
    code, receipt = run(sender, monkeypatch)
    assert code == 1 and receipt["publication"] == "uncertain"
    assert receipt["observed_comment_id"] == 99 and len(sender.posts) == 1
    assert receipt["cleanup"] == "completed"


def test_transport_never_refreshes_or_repeats_a_post():
    sender = Sender()
    client = transport(sender)
    try:
        client.open_publisher()
        calls_before = list(sender.calls)
        with pytest.raises(GitHubError, match="token_unavailable"):
            client._installation_credentials()
        assert sender.calls == calls_before
        client.publish()
        with pytest.raises(GitHubError, match="post_already_attempted"):
            client.publish()
        client._clock = lambda: NOW + 4000
        with pytest.raises(GitHubError, match="token_unavailable"):
            client.observe(99)
    finally:
        client.close_publisher()
    assert len(sender.posts) == 1
    assert sum(call[1].endswith("access_tokens") for call in sender.calls) == 1


@pytest.mark.parametrize("part", ["base", "head", "artifact", "installation"])
def test_boolean_identity_cannot_match_integer_one(part):
    sender = Sender()
    value = replace(target(), repository_id=1, app_id=1)
    client = OperatorCommentTransport(value, BODY, private_key_pem=KEY, sender=sender,
                                      jwt_encoder=lambda *_: "jwt-test", clock=lambda: NOW)
    if part == "artifact":
        sender.artifact["performed_via_github_app"]["id"] = True
        with pytest.raises(GitHubError, match="readback_mismatch"):
            client._artifact(sender.artifact)
    elif part == "installation":
        sender.app["id"] = 1
        sender.overrides[("GET", "/app/installations/23")] = {
            "id": 23, "app_id": True, "app_slug": "coordinator", "suspended_at": None,
        }
        with pytest.raises(GitHubError, match="installation_mismatch"):
            client.open_publisher()
        assert not any(call[0] == "POST" for call in sender.calls)
    else:
        sender.pr["base"]["repo"]["id"] = 1
        sender.pr["head"]["repo"]["id"] = 1
        sender.pr[part]["repo"]["id"] = True
        client._operator_ready = True
        client._operator_get = lambda path: sender.pr if "/pulls/" in path else sender.ref
        with pytest.raises(GitHubError, match="target_mismatch|target_moved"):
            client.require_target(fresh=True)


@pytest.mark.parametrize("field,value", [
    ("repository_id", True), ("pr_number", 0), ("owner", ".."), ("head_ref", "../main"),
    ("base_ref", "main\n"), ("app_slug", "other/[bot]"), ("head_sha", "A" * 40),
])
def test_invalid_target_refused_before_authentication(field, value):
    with pytest.raises(ValueError):
        replace(target(), **{field: value})


def intent(body=BODY):
    import hashlib
    return {**asdict(target()), "schema_version": "1", "remote": "origin",
            "body_sha256": hashlib.sha256(body.encode()).hexdigest()}
