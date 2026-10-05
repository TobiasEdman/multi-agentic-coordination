from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time

import pytest

from agentic_task.github_app import (
    BoundedGitHubSender, GITHUB_API_ORIGIN, HTTPResponse,
    PULL_RETARGET_PERMISSIONS, PullRetargetTarget, PullRetargetTransport,
)
from agentic_task.github_integration import GitHubError
from test_coordinator_comment import KEY, NOW, TOKEN, target as comment_target


def target():
    current = replace(comment_target(), base_ref="agent/te/codex/parent")
    return PullRetargetTarget(**asdict(current), new_base_ref="main", new_base_sha="c" * 40)


class Sender:
    def __init__(self):
        t = target()
        self.calls = []
        self.overrides = {}
        self.app = {"id": t.app_id, "node_id": t.app_node_id, "slug": t.app_slug}
        self.bot = {"id": t.bot_id, "node_id": t.bot_node_id, "login": t.bot_login, "type": "Bot"}
        self.repo = {"id": t.repository_id, "node_id": t.repository_node_id, "full_name": "owner/repo"}
        self.pr = {"number": t.pr_number, "node_id": t.pr_node_id, "state": "open", "merged": False,
                   "head": {"ref": t.head_ref, "sha": t.head_sha, "repo": self.repo.copy()},
                   "base": {"ref": t.base_ref, "sha": "d" * 40, "repo": self.repo.copy()}}
        self.old_ref = {"ref": "refs/heads/" + t.base_ref, "object": {"type": "commit", "sha": t.base_sha}}
        self.new_ref = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": t.new_base_sha}}
        self.branch = {"name": "main", "protected": True, "commit": {"sha": t.new_base_sha}}
        self.envelope = {
            "token": TOKEN,
            "expires_at": datetime.fromtimestamp(NOW + 3600, timezone.utc).isoformat(),
            "permissions": dict(PULL_RETARGET_PERMISSIONS),
            "repositories": [self.repo.copy()], "repository_selection": "selected",
        }
        self.installation = {"id": 23, "app_id": 17, "app_slug": "coordinator", "suspended_at": None}
        self.after_patch = None

    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        path = url.removeprefix(GITHUB_API_ORIGIN)
        payload = json.loads(body) if body else None
        self.calls.append((method, path, payload))
        if method == "PATCH":
            assert path == "/repos/owner/repo/pulls/41" and payload == {"base": "main"}
            assert headers["Authorization"] == "Bearer " + TOKEN
            self.pr["base"]["ref"] = "main"
            self.pr["base"]["sha"] = target().new_base_sha
        routes = {
            ("GET", "/app"): self.app,
            ("GET", "/app/installations/23"): self.installation,
            ("POST", "/app/installations/23/access_tokens"): self.envelope,
            ("GET", "/users/coordinator%5Bbot%5D"): self.bot,
            ("GET", "/repos/owner/repo"): self.repo,
            ("GET", "/repos/owner/repo/pulls/41"): self.pr,
            ("GET", "/repos/owner/repo/git/ref/heads/agent%2Fte%2Fcodex%2Fparent"): self.old_ref,
            ("GET", "/repos/owner/repo/git/ref/heads/main"): self.new_ref,
            ("GET", "/repos/owner/repo/branches/main"): self.branch,
            ("PATCH", "/repos/owner/repo/pulls/41"): self.pr,
            ("DELETE", "/installation/token"): {},
        }
        value = self.overrides.get((method, path), routes[(method, path)])
        if isinstance(value, Exception):
            raise value
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        if method == "PATCH" and self.after_patch:
            self.after_patch(self)
        return HTTPResponse(200, {}, data, url)

    @property
    def patches(self):
        return [call for call in self.calls if call[0] == "PATCH"]


def transport(sender):
    return PullRetargetTransport(target(), private_key_pem=KEY, sender=sender,
                                 jwt_encoder=lambda *_: "jwt-test", clock=lambda: NOW)


def test_exact_base_only_effect_and_one_token_cleanup():
    sender = Sender()
    t = transport(sender)
    try:
        t.open_publisher()
        result = t.retarget()
    finally:
        t.close_publisher()
    assert result["effect_observed"] is True
    assert result["head_sha"] == target().head_sha
    assert result["old_base_sha"] == target().base_sha
    assert result["new_base_sha"] == target().new_base_sha
    assert sender.patches == [("PATCH", "/repos/owner/repo/pulls/41", {"base": "main"})]
    assert [c for c in sender.calls if c[0] == "POST"] == [
        ("POST", "/app/installations/23/access_tokens", {
            "repository_ids": [123], "permissions": {
                "contents": "read", "metadata": "read", "pull_requests": "write",
            },
        }),
    ]
    assert sender.calls[-1] == ("DELETE", "/installation/token", None)
    assert t.cleanup_state == "completed" and TOKEN not in json.dumps(result)


@pytest.mark.parametrize("subject,field,value", [
    ("app", "id", 18), ("app", "node_id", "WRONG"), ("app", "slug", "wrong"),
    ("installation", "id", 24), ("installation", "app_slug", "wrong"),
    ("installation", "suspended_at", "today"),
    ("bot", "id", 30), ("bot", "node_id", "WRONG"), ("bot", "type", "User"),
    ("repo", "id", 999), ("repo", "node_id", "WRONG"),
    ("pr", "number", 42), ("pr", "node_id", "WRONG"), ("pr", "state", "closed"),
    ("pr", "merged", True), ("pr", "head", None), ("pr", "base", {}),
    ("old_ref", "ref", "refs/heads/other"),
    ("old_ref", "object", {"type": "commit", "sha": "e" * 40}),
    ("new_ref", "object", {"type": "tag", "sha": "c" * 40}),
    ("new_ref", "object", {"type": "commit", "sha": "e" * 40}),
    ("branch", "name", "another"), ("branch", "protected", False),
    ("branch", "protected", 1), ("branch", "commit", {"sha": "e" * 40}),
])
def test_authenticated_scope_mismatch_prevents_patch(subject, field, value):
    sender = Sender()
    getattr(sender, subject)[field] = value
    t = transport(sender)
    try:
        with pytest.raises(GitHubError):
            t.open_publisher()
            t.retarget()
        assert not t.patch_attempted and not sender.patches
    finally:
        t.close_publisher()


@pytest.mark.parametrize("side,field,value", [
    ("head", "sha", "e" * 40), ("head", "ref", "other"),
    ("head", "repo", {"id": 999, "node_id": "REPO_123"}),
    ("base", "ref", "main"), ("base", "repo", {"id": 123, "node_id": "WRONG"}),
])
def test_moved_forked_or_already_retargeted_pull_is_not_changed(side, field, value):
    sender = Sender()
    sender.pr[side][field] = value
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError):
            t.retarget()
        assert not t.patch_attempted and not sender.patches
    finally:
        t.close_publisher()


@pytest.mark.parametrize("mutation", ["contents_write", "extra_repo", "wrong_node", "expiry"])
def test_rejected_issued_token_is_retained_for_revocation(mutation):
    sender = Sender()
    if mutation == "contents_write":
        sender.envelope["permissions"]["contents"] = "write"
    elif mutation == "extra_repo":
        sender.envelope["repositories"].append(sender.repo.copy())
    elif mutation == "wrong_node":
        sender.envelope["repositories"][0]["node_id"] = "WRONG"
    else:
        sender.envelope["expires_at"] = "invalid"
    t = transport(sender)
    try:
        with pytest.raises(GitHubError):
            t.open_publisher()
    finally:
        t.close_publisher()
    assert not sender.patches and t.cleanup_state == "completed"
    assert sender.calls[-1] == ("DELETE", "/installation/token", None)


@pytest.mark.parametrize("response", [TimeoutError("lost"), b"{broken", {}])
def test_unverified_patch_is_never_replayed(response):
    sender = Sender()
    sender.overrides[("PATCH", "/repos/owner/repo/pulls/41")] = response
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError):
            t.retarget()
        with pytest.raises(GitHubError, match="already_attempted"):
            t.retarget()
        assert t.patch_attempted and len(sender.patches) == 1
    finally:
        t.close_publisher()
    assert t.cleanup_state == "completed"


def test_head_race_after_patch_is_detected_without_rollback_or_retry():
    sender = Sender()
    sender.after_patch = lambda s: s.pr["head"].update(sha="e" * 40)
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError, match="target_moved"):
            t.retarget()
        assert t.observed_base_ref == "main" and t.patch_attempted
        with pytest.raises(GitHubError, match="already_attempted"):
            t.retarget()
    finally:
        t.close_publisher()
    assert len(sender.patches) == 1


def test_new_base_race_after_patch_is_detected():
    sender = Sender()
    sender.after_patch = lambda s: s.new_ref["object"].update(sha="e" * 40)
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError, match="base_moved"):
            t.retarget()
        assert len(sender.patches) == 1 and t.observed_base_ref == "main"
    finally:
        t.close_publisher()


def test_failed_cleanup_preserves_a_confirmed_effect():
    sender = Sender()
    t = transport(sender)
    t.open_publisher()
    result = t.retarget()
    sender.overrides[("DELETE", "/installation/token")] = TimeoutError("revoke lost")
    with pytest.raises(GitHubError):
        t.close_publisher()
    assert result["effect_observed"] and t.cleanup_state == "uncertain"
    assert len(sender.patches) == 1


def test_no_inherited_request_refresh_or_second_mint():
    sender = Sender()
    t = transport(sender)
    for method, path, body in [
        ("PATCH", "/repos/owner/repo/pulls/41", {"base": "other"}),
        ("POST", "/repos/owner/repo/issues/41/comments", {"body": "not allowed"}),
        ("PUT", "/repos/owner/repo/pulls/41/merge", {"sha": "a" * 40}),
    ]:
        with pytest.raises(GitHubError, match="not_allowed"):
            t.request(method, path, body=body)
    with pytest.raises(GitHubError):
        t._installation_credentials()
    with pytest.raises(GitHubError):
        t.retarget()
    assert not sender.calls
    t.open_publisher()
    with pytest.raises(GitHubError, match="already_started"):
        t.open_publisher()
    t.close_publisher()
    assert len([c for c in sender.calls if c[0] == "POST"]) == 1


@pytest.mark.parametrize("changes", [
    {"new_base_ref": "../main"}, {"new_base_sha": "bad"},
    {"new_base_ref": "agent/te/codex/parent"},
    {"new_base_ref": "agent/te/codex/comment"},
])
def test_destination_is_validated_before_any_credential_use(changes):
    with pytest.raises(ValueError):
        replace(target(), **changes)


def test_default_sender_is_the_bounded_worker():
    t = PullRetargetTransport(target(), private_key_pem=KEY)
    assert isinstance(t._sender, BoundedGitHubSender)
    t.close_publisher()


@pytest.mark.parametrize("fault", [None, "disconnect", "slow_body"])
def test_actual_http_helper_carries_patch_and_retires(fault):
    """Real HTTP and IPC, with only synthetic credentials and target data."""
    sender = Sender()
    errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_request(self):
            try:
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                response = sender(self.command, GITHUB_API_ORIGIN + self.path,
                                  dict(self.headers), body, 5, 1_000_000)
                if self.command == "PATCH" and fault == "disconnect":
                    self.close_connection = True
                    return
                self.send_response(response.status)
                self.send_header("Content-Length", str(len(response.body)))
                self.end_headers()
                if self.command == "PATCH" and fault == "slow_body":
                    self.wfile.write(response.body[:1])
                    self.wfile.flush()
                    time.sleep(1)
                    self.close_connection = True
                    return
                self.wfile.write(response.body)
            except Exception as error:
                errors.append(type(error).__name__)
                self.close_connection = True

        do_GET = do_POST = do_PATCH = do_DELETE = do_request

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    bounded = BoundedGitHubSender()

    def local(method, url, headers, body, timeout, limit):
        endpoint = url.replace(GITHUB_API_ORIGIN, f"http://127.0.0.1:{server.server_port}", 1)
        response = bounded(method, endpoint, headers, body, timeout, limit)
        return HTTPResponse(response.status, response.headers, response.body, url)

    t = transport(local)
    try:
        t.open_publisher()
        if fault:
            t._timeout = 0.5
            started = time.monotonic()
            with pytest.raises(GitHubError):
                t.retarget()
            assert time.monotonic() - started < 3
            assert t.patch_attempted and sender.pr["base"]["ref"] == "main"
            with pytest.raises(GitHubError, match="already_attempted"):
                t.retarget()
            t._timeout = 5
        else:
            assert t.retarget()["effect_observed"]
        t.close_publisher()
        assert t.cleanup_state == "completed"
        assert len(sender.patches) == 1 and not errors
    finally:
        bounded.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
