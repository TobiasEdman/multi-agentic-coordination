"""PullBranchUpdateTransport: one App-authored update-branch PUT (task 0081).

Synthetic HTTP only. The sender models GitHub's asynchronous 202: the PR head
moves to the update commit after a configurable number of PR reads.
"""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timezone
import json

import pytest

from agentic_task.github_app import (
    BoundedGitHubSender, GITHUB_API_ORIGIN, HTTPResponse,
    PULL_BRANCH_UPDATE_PERMISSIONS, PullBranchUpdateTarget, PullBranchUpdateTransport,
)
from agentic_task.github_integration import GitHubError
from agentic_task.verdict_publication import commit_runtimes
from test_coordinator_comment import KEY, NOW, TOKEN, target as comment_target

HEAD = "a" * 40
BASE = "b" * 40
NEW_HEAD = "d" * 40
PR_PATH = "/repos/owner/repo/pulls/41"
PUT_PATH = PR_PATH + "/update-branch"
COMMIT_PATH = "/repos/owner/repo/git/commits/" + NEW_HEAD
BOT_EMAIL = "29+coordinator[bot]@users.noreply.github.com"


def target() -> PullBranchUpdateTarget:
    return PullBranchUpdateTarget(**asdict(comment_target()))


class Sender:
    def __init__(self, *, lag: int = 1):
        t = target()
        self.calls = []
        self.overrides = {}
        self.lag = lag  # PR reads after the PUT before the head moves
        self.updated = False
        self.reads_after_put = 0
        self.app = {"id": t.app_id, "node_id": t.app_node_id, "slug": t.app_slug}
        self.bot = {"id": t.bot_id, "node_id": t.bot_node_id, "login": t.bot_login, "type": "Bot"}
        self.repo = {"id": t.repository_id, "node_id": t.repository_node_id,
                     "full_name": "owner/repo", "default_branch": "main"}
        self.pr = {"number": t.pr_number, "node_id": t.pr_node_id, "state": "open", "merged": False,
                   "head": {"ref": t.head_ref, "sha": HEAD, "repo": self.repo.copy()},
                   "base": {"ref": "main", "sha": "c" * 40, "repo": self.repo.copy()}}
        self.ref = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": BASE}}
        self.branch = {"name": "main", "protected": True, "commit": {"sha": BASE}}
        self.envelope = {
            "token": TOKEN,
            "expires_at": datetime.fromtimestamp(NOW + 3600, timezone.utc).isoformat(),
            "permissions": dict(PULL_BRANCH_UPDATE_PERMISSIONS),
            "repositories": [self.repo.copy()], "repository_selection": "selected",
        }
        self.installation = {"id": 23, "app_id": 17, "app_slug": "coordinator", "suspended_at": None}
        self.commit = {
            "sha": NEW_HEAD,
            "parents": [{"sha": HEAD}, {"sha": BASE}],
            "author": {"name": "coordinator[bot]", "email": BOT_EMAIL},
            "committer": {"name": "GitHub", "email": "noreply@github.com"},
            "message": "Merge branch 'main' into agent/te/codex/comment",
        }
        self.accepted = {"message": "Updating pull request branch.",
                         "url": "https://github.com/owner/repo/pull/41"}

    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        path = url.removeprefix(GITHUB_API_ORIGIN)
        payload = json.loads(body) if body else None
        self.calls.append((method, path, payload))
        if method == "PUT":
            assert headers["Authorization"] == "Bearer " + TOKEN
        if (method, path) == ("GET", PR_PATH) and self.puts and not self.updated:
            self.reads_after_put += 1
            if self.reads_after_put >= self.lag:
                self.pr["head"]["sha"] = NEW_HEAD
                self.updated = True
        routes = {
            ("GET", "/app"): self.app,
            ("GET", "/app/installations/23"): self.installation,
            ("POST", "/app/installations/23/access_tokens"): self.envelope,
            ("GET", "/users/coordinator%5Bbot%5D"): self.bot,
            ("GET", "/repos/owner/repo"): self.repo,
            ("GET", PR_PATH): self.pr,
            ("GET", "/repos/owner/repo/git/ref/heads/main"): self.ref,
            ("GET", "/repos/owner/repo/branches/main"): self.branch,
            ("PUT", PUT_PATH): (202, self.accepted),
            ("GET", COMMIT_PATH): self.commit,
            ("DELETE", "/installation/token"): (204, b""),
        }
        value = self.overrides.get((method, path), routes[(method, path)])
        if isinstance(value, Exception):
            raise value
        status = 200
        if isinstance(value, tuple):
            status, value = value
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        return HTTPResponse(status, {}, data, url)

    @property
    def puts(self):
        return [call for call in self.calls if call[0] == "PUT"]

    @property
    def mints(self):
        return [call for call in self.calls if call[0] == "POST"]

    @property
    def revokes(self):
        return [call for call in self.calls if call == ("DELETE", "/installation/token", None)]


class PollClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def transport(sender, clock=None, **kwargs):
    clock = clock or PollClock()
    return PullBranchUpdateTransport(
        target(), private_key_pem=KEY, sender=sender, jwt_encoder=lambda *_: "jwt-test",
        clock=lambda: NOW, poll_clock=clock, sleep=clock.sleep, **kwargs,
    )


def run(sender, clock=None, **kwargs):
    t = transport(sender, clock, **kwargs)
    try:
        t.open_publisher()
        result = t.update()
    finally:
        t.close_publisher()
    return t, result


def test_confirmed_update_is_one_pinned_put_by_the_bot_and_one_revoked_token():
    sender = Sender(lag=3)
    clock = PollClock()
    t, result = run(sender, clock)
    assert result.outcome == "confirmed" and result.reason is None
    assert result.new_head_sha == NEW_HEAD and t.observed_new_head == NEW_HEAD
    assert result.parents == (HEAD, BASE)
    assert result.author_email == BOT_EMAIL
    assert sender.puts == [("PUT", PUT_PATH, {"expected_head_sha": HEAD})]
    assert sender.mints == [("POST", "/app/installations/23/access_tokens", {
        "repository_ids": [123],
        "permissions": {"contents": "write", "metadata": "read", "pull_requests": "write"},
    })]
    assert sender.calls[-1] == ("DELETE", "/installation/token", None)
    assert len(sender.revokes) == 1 and t.cleanup_state == "completed"
    assert sender.reads_after_put == 3 and clock.sleeps == [3.0, 3.0, 3.0]
    assert TOKEN not in repr(result)
    # Every write goes through the one PUT; nothing else mutates the repository.
    writes = [c for c in sender.calls if c[0] not in {"GET"}]
    assert [c[0] for c in writes] == ["POST", "PUT", "DELETE"]


def test_update_commit_by_the_bot_adds_no_vendor_runtime():
    assert commit_runtimes([{"commit": {
        "author": {"email": "322525577+multi-agentic-coordinator[bot]@users.noreply.github.com"},
        "message": "Merge branch 'main' into agent/x",
    }}]) == set()
    sender = Sender()
    _, result = run(sender)
    assert result.outcome == "confirmed"
    assert commit_runtimes([{"commit": {
        "author": {"email": result.author_email}, "message": sender.commit["message"],
    }}]) == set()


def test_expected_head_mismatch_422_is_refused_without_polling():
    sender = Sender()
    sender.overrides[("PUT", PUT_PATH)] = (422, {"message": "expected head sha didn't match"})
    t, result = run(sender)
    assert result.outcome == "refused" and result.reason == "pull_branch_update_rejected_422"
    assert result.new_head_sha is None and t.update_attempted
    assert len(sender.puts) == 1 and sender.reads_after_put == 0
    assert t.cleanup_state == "completed" and len(sender.revokes) == 1


@pytest.mark.parametrize("subject,field,value", [
    ("app", "id", 18), ("app", "node_id", "WRONG"), ("app", "slug", "wrong"),
    ("installation", "id", 24), ("installation", "app_id", 18),
    ("installation", "app_slug", "wrong"), ("installation", "suspended_at", "today"),
    ("bot", "id", 30), ("bot", "node_id", "WRONG"), ("bot", "login", "other[bot]"),
    ("bot", "type", "User"),
    ("repo", "id", 999), ("repo", "node_id", "WRONG"), ("repo", "full_name", "owner/other"),
    ("repo", "default_branch", "develop"),
])
def test_identity_mismatch_prevents_any_write(subject, field, value):
    sender = Sender()
    getattr(sender, subject)[field] = value
    t = transport(sender)
    try:
        with pytest.raises(GitHubError):
            t.open_publisher()
        with pytest.raises(GitHubError, match="publisher_unverified"):
            t.update()
    finally:
        t.close_publisher()
    assert not sender.puts and not t.update_attempted
    minted = any(c[1].endswith("/access_tokens") for c in sender.calls)
    assert len(sender.revokes) == (1 if minted else 0)
    assert t.cleanup_state == ("completed" if minted else "not_needed")


@pytest.mark.parametrize("mutation", [
    "contents_read", "extra_permission", "extra_repo", "wrong_repo_id", "wrong_node",
    "all_repositories", "expiry",
])
def test_rejected_token_envelope_is_revoked_and_never_used(mutation):
    sender = Sender()
    envelope = sender.envelope
    if mutation == "contents_read":
        envelope["permissions"]["contents"] = "read"
    elif mutation == "extra_permission":
        envelope["permissions"]["workflows"] = "write"
    elif mutation == "extra_repo":
        envelope["repositories"].append(sender.repo.copy())
    elif mutation == "wrong_repo_id":
        envelope["repositories"][0]["id"] = 999
    elif mutation == "wrong_node":
        envelope["repositories"][0]["node_id"] = "WRONG"
    elif mutation == "all_repositories":
        envelope["repository_selection"] = "all"
    else:
        envelope["expires_at"] = "invalid"
    t = transport(sender)
    try:
        with pytest.raises(GitHubError):
            t.open_publisher()
    finally:
        t.close_publisher()
    assert not sender.puts and t.cleanup_state == "completed"
    assert sender.calls[-1] == ("DELETE", "/installation/token", None)
    assert not any(c[1].startswith("/users/") for c in sender.calls)


@pytest.mark.parametrize("status", [403, 422])
def test_installation_without_contents_write_refuses_and_reports(status):
    sender = Sender()
    sender.overrides[("POST", "/app/installations/23/access_tokens")] = (
        status, {"message": "The permissions requested are not granted to this installation."},
    )
    t = transport(sender)
    try:
        with pytest.raises(GitHubError, match="permission_unavailable"):
            t.open_publisher()
    finally:
        t.close_publisher()
    assert not sender.puts and not sender.revokes and t.cleanup_state == "not_needed"


def _fork(s):
    s.pr["head"]["repo"] = {"id": 999, "node_id": "FORK_999", "full_name": "fork/repo"}


def _deleted_fork(s):
    s.pr["head"]["repo"] = None


@pytest.mark.parametrize("mutate,reason", [
    (_fork, "pull_branch_update_fork_refused"),
    (_deleted_fork, "pull_branch_update_fork_refused"),
    (lambda s: s.pr.update(state="closed"), "pull_branch_update_not_open"),
    (lambda s: s.pr.update(merged=True), "pull_branch_update_not_open"),
    (lambda s: s.pr["head"].update(ref="feature/x"), "pull_branch_update_head_not_agent"),
    (lambda s: s.pr["head"].update(ref="agent/te/codex/other"), "pull_branch_update_head_moved"),
    (lambda s: s.pr["head"].update(sha="e" * 40), "pull_branch_update_head_moved"),
    (lambda s: s.pr["base"].update(ref="develop"), "pull_branch_update_base_ref_changed"),
    (lambda s: s.pr["base"].update(repo={"id": 999, "node_id": "X_999"}),
     "pull_branch_update_repository_mismatch"),
    (lambda s: s.pr.update(number=42), "pull_branch_update_target_mismatch"),
    (lambda s: s.pr.update(node_id="WRONG"), "pull_branch_update_target_mismatch"),
    (lambda s: s.pr.update(head=None), "pull_branch_update_target_malformed"),
    (lambda s: s.ref["object"].update(sha="e" * 40), "pull_branch_update_base_moved"),
    (lambda s: s.ref["object"].update(type="tag"), "pull_branch_update_base_moved"),
    (lambda s: s.ref.update(ref="refs/heads/other"), "pull_branch_update_base_moved"),
    (lambda s: s.branch.update(protected=False), "pull_branch_update_base_unprotected"),
    (lambda s: s.branch.update(protected=1), "pull_branch_update_base_unprotected"),
    (lambda s: s.branch.update(name="other"), "pull_branch_update_base_unprotected"),
    (lambda s: s.branch.update(commit={"sha": "e" * 40}), "pull_branch_update_base_moved"),
])
def test_pre_write_refusals_never_send_the_put(mutate, reason):
    sender = Sender()
    t = transport(sender)
    try:
        t.open_publisher()
        mutate(sender)
        result = t.update()
    finally:
        t.close_publisher()
    assert result.outcome == "refused" and result.reason == reason
    assert not sender.puts and not t.update_attempted
    assert t.cleanup_state == "completed" and len(sender.revokes) == 1


@pytest.mark.parametrize("changes", [
    {"head_ref": "feature/x"}, {"head_ref": "main"}, {"head_ref": "agent"},
    {"head_ref": "agent/../main"}, {"head_ref": "agent/x", "base_ref": "agent/x"},
])
def test_non_agent_head_is_refused_before_any_credential_use(changes):
    with pytest.raises(ValueError):
        PullBranchUpdateTarget(**{**asdict(comment_target()), **changes})


def test_deadline_without_head_change_is_uncertain_and_bounded():
    sender = Sender(lag=10_000)
    clock = PollClock()
    t, result = run(sender, clock, poll_deadline_seconds=9, poll_interval_seconds=3)
    assert result.outcome == "uncertain"
    assert result.reason == "pull_branch_update_deadline_without_head_change"
    assert result.new_head_sha is None and t.update_attempted
    assert len(sender.puts) == 1 and sender.reads_after_put == 3 and clock.now == 9
    assert t.cleanup_state == "completed"


def test_poll_reads_are_bounded_even_if_the_clock_stalls():
    stalled = Sender(lag=10_000)
    frozen = PollClock()
    frozen.sleep = lambda seconds: None  # time never advances
    t = transport(stalled, frozen, poll_deadline_seconds=9, poll_interval_seconds=3)
    try:
        t.open_publisher()
        result = t.update()
    finally:
        t.close_publisher()
    assert result.outcome == "uncertain" and stalled.reads_after_put == 4


@pytest.mark.parametrize("parents", [
    [{"sha": BASE}, {"sha": HEAD}],
    [{"sha": HEAD}, {"sha": "e" * 40}],
    [{"sha": "e" * 40}, {"sha": BASE}],
    [{"sha": HEAD}],
    [{"sha": HEAD}, {"sha": BASE}, {"sha": "e" * 40}],
    [{"sha": HEAD}, "junk", {"sha": BASE}],
    [{"sha": HEAD}, None, {"sha": BASE}],
    [HEAD, BASE],
    None,
])
def test_unexpected_parents_are_uncertain_never_confirmed(parents):
    sender = Sender()
    sender.commit["parents"] = parents
    t, result = run(sender)
    assert result.outcome == "uncertain"
    assert result.reason == "pull_branch_update_parents_unexpected"
    assert result.new_head_sha == NEW_HEAD
    expected = None if parents is None else tuple(
        p["sha"] if isinstance(p, dict) else "<malformed>" for p in parents
    )
    assert result.parents == expected
    assert len(sender.puts) == 1 and t.cleanup_state == "completed"


@pytest.mark.parametrize("author", [
    {"email": "noreply@anthropic.com"},
    {"email": "30+coordinator[bot]@users.noreply.github.com"},
    {"email": "29+other[bot]@users.noreply.github.com"},
    {"email": "noreply@github.com"},
    {},
    None,
])
def test_unexpected_author_is_uncertain_never_confirmed(author):
    sender = Sender()
    sender.commit["author"] = author
    t, result = run(sender)
    assert result.outcome == "uncertain"
    assert result.reason == "pull_branch_update_author_unexpected"
    assert result.parents == (HEAD, BASE)
    assert result.author_email == (author or {}).get("email")


def test_commit_readback_for_another_sha_is_uncertain():
    sender = Sender()
    sender.commit["sha"] = "e" * 40
    _, result = run(sender)
    assert result.outcome == "uncertain"
    assert result.reason == "pull_branch_update_commit_mismatch"


@pytest.mark.parametrize("mutate,reason", [
    (lambda s: s.pr.update(state="closed"), "pull_branch_update_not_open"),
    (lambda s: s.pr["head"].update(ref="agent/te/codex/other"), "pull_branch_update_head_moved"),
    (lambda s: (s.pr["head"].update(sha="NOT-A-SHA"), setattr(s, "updated", True)),
     "pull_branch_update_head_malformed"),
    (lambda s: s.overrides.update({("GET", PR_PATH): TimeoutError("lost")}),
     "github_transport_failed"),
    (lambda s: s.overrides.update({("GET", COMMIT_PATH): (404, {})}), "not_found"),
])
def test_unverifiable_effect_after_the_put_is_uncertain(mutate, reason):
    sender = Sender()
    original = sender.__call__

    def after_put(method, url, *rest):
        response = original(method, url, *rest)
        if method == "PUT":
            mutate(sender)
        return response

    t = transport(after_put)
    try:
        t.open_publisher()
        result = t.update()
    finally:
        t.close_publisher()
    assert result.outcome == "uncertain" and result.reason == reason
    assert len(sender.puts) == 1 and t.update_attempted and t.cleanup_state == "completed"


@pytest.mark.parametrize("response,reason", [
    (TimeoutError("lost"), "github_transport_failed"),
    ((500, {"message": "boom"}), "github_http_error"),
    ((403, {"message": "forbidden"}), "github_permission_denied"),
    ((202, b"{broken"), "invalid_git_host_response"),
])
def test_failed_put_is_uncertain_and_never_retried(response, reason):
    sender = Sender()
    sender.overrides[("PUT", PUT_PATH)] = response
    t = transport(sender)
    try:
        t.open_publisher()
        result = t.update()
        assert result.outcome == "uncertain" and result.reason == reason
        assert t.update_attempted
        with pytest.raises(GitHubError, match="already_attempted"):
            t.update()
    finally:
        t.close_publisher()
    assert len(sender.puts) == 1 and sender.reads_after_put == 0
    assert t.cleanup_state == "completed" and len(sender.revokes) == 1


def test_second_update_after_confirmation_never_sends_another_put():
    sender = Sender()
    t = transport(sender)
    try:
        t.open_publisher()
        assert t.update().outcome == "confirmed"
        with pytest.raises(GitHubError, match="already_attempted"):
            t.update()
    finally:
        t.close_publisher()
    assert len(sender.puts) == 1


def test_second_update_after_refusal_never_sends_a_put():
    sender = Sender()
    sender.branch["protected"] = False
    t = transport(sender)
    try:
        t.open_publisher()
        assert t.update().outcome == "refused"
        sender.branch["protected"] = True
        with pytest.raises(GitHubError, match="already_attempted"):
            t.update()
    finally:
        t.close_publisher()
    assert not sender.puts


@pytest.mark.parametrize("failure,state", [
    (TimeoutError("revoke lost"), "uncertain"),
    ((401, {"message": "bad credentials"}), "failed"),
])
def test_failed_cleanup_is_recorded_independently_of_a_confirmed_effect(failure, state):
    sender = Sender()
    t = transport(sender)
    t.open_publisher()
    result = t.update()
    sender.overrides[("DELETE", "/installation/token")] = failure
    with pytest.raises(GitHubError):
        t.close_publisher()
    assert result.outcome == "confirmed" and t.cleanup_state == state
    assert len(sender.puts) == 1


def test_token_is_revoked_when_the_operation_raises_unexpectedly():
    sender = Sender()
    sender.overrides[("GET", "/users/coordinator%5Bbot%5D")] = TimeoutError("lost")
    t = transport(sender)
    try:
        with pytest.raises(GitHubError):
            t.open_publisher()
    finally:
        t.close_publisher()
    assert t.cleanup_state == "completed" and len(sender.revokes) == 1


def test_no_inherited_request_refresh_or_second_mint():
    sender = Sender()
    t = transport(sender)
    for method, path, body in [
        ("PUT", PUT_PATH, {"expected_head_sha": HEAD}),
        ("PUT", PR_PATH + "/merge", {"sha": HEAD}),
        ("PATCH", PR_PATH, {"base": "other"}),
        ("POST", "/repos/owner/repo/git/refs", {"ref": "refs/heads/x", "sha": HEAD}),
        ("GET", "/repos/owner/repo/git/ref/heads/main", None),
    ]:
        with pytest.raises(GitHubError, match="not_allowed"):
            t.request(method, path, body=body)
    with pytest.raises(GitHubError):
        t._installation_credentials()
    with pytest.raises(GitHubError, match="publisher_unverified"):
        t.update()
    assert not sender.calls
    t.open_publisher()
    with pytest.raises(GitHubError, match="already_started"):
        t.open_publisher()
    with pytest.raises(GitHubError, match="not_allowed"):
        t._update_get("/repos/owner/repo/contents/README.md")
    t.close_publisher()
    assert len(sender.mints) == 1 and not sender.puts


@pytest.mark.parametrize("kwargs", [
    {"poll_deadline_seconds": 0}, {"poll_interval_seconds": 0},
    {"poll_deadline_seconds": 3, "poll_interval_seconds": 4},
    {"poll_deadline_seconds": 601}, {"poll_interval_seconds": True},
    {"poll_deadline_seconds": "90"},
])
def test_polling_bounds_are_validated(kwargs):
    with pytest.raises(ValueError):
        transport(Sender(), **kwargs)


def test_rejects_targets_of_another_type():
    with pytest.raises(ValueError):
        PullBranchUpdateTransport(comment_target(), private_key_pem=KEY)


def test_default_sender_is_the_bounded_worker():
    t = PullBranchUpdateTransport(target(), private_key_pem=KEY)
    assert isinstance(t._sender, BoundedGitHubSender)
    t.close_publisher()
    assert replace(target(), head_sha="e" * 40).bot_email == BOT_EMAIL
