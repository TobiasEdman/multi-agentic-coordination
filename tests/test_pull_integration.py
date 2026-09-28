from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest

from agentic_task.github_app import (
    GITHUB_API_ORIGIN,
    HTTPResponse,
    PULL_INTEGRATION_PERMISSIONS,
    OperatorCommentTarget,
    PullIntegrationTransport,
)
from agentic_task.github_integration import GitHubError

NOW = 1_790_000_000.0
TOKEN = "ghs_test-secret-not-for-output"
KEY = b"test-private-key-not-for-output"
HEAD = "a" * 40
BASE = "b" * 40
RESULT = "d" * 40
MESSAGE = "Reviewed on the exact head and base.\n"


def target() -> OperatorCommentTarget:
    return OperatorCommentTarget(
        owner="owner",
        repository="repo",
        repository_id=123,
        repository_node_id="REPO_123",
        pr_number=41,
        pr_node_id="PR_041",
        head_ref="agent/te/codex/work",
        head_sha=HEAD,
        base_ref="main",
        base_sha=BASE,
        app_id=17,
        app_node_id="APP_017",
        app_slug="coordinator",
        installation_id=23,
        bot_id=29,
        bot_node_id="BOT_029",
    )


class Sender:
    def __init__(self):
        self.calls = []
        self.overrides = {}
        t = target()
        self.app = {"id": t.app_id, "node_id": t.app_node_id, "slug": t.app_slug}
        self.bot = {"id": t.bot_id, "node_id": t.bot_node_id, "login": t.bot_login, "type": "Bot"}
        self.repo = {
            "id": t.repository_id,
            "node_id": t.repository_node_id,
            "full_name": "owner/repo",
        }
        self.pr = {
            "number": t.pr_number,
            "node_id": t.pr_node_id,
            "state": "open",
            "merged": False,
            "draft": False,
            "mergeable": True,
            "mergeable_state": "clean",
            "head": {"ref": t.head_ref, "sha": HEAD, "repo": self.repo.copy()},
            "base": {"ref": t.base_ref, "sha": "c" * 40, "repo": self.repo.copy()},
        }
        self.ref = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": BASE}}
        self.envelope = {
            "token": TOKEN,
            "expires_at": datetime.fromtimestamp(NOW + 3600, timezone.utc).isoformat(),
            "permissions": dict(PULL_INTEGRATION_PERMISSIONS),
            "repositories": [self.repo.copy()],
            "repository_selection": "selected",
        }
        self.result = {"merged": True, "sha": RESULT}
        self.commit = {"sha": RESULT, "parents": [{"sha": BASE}, {"sha": HEAD}]}

    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        path = url.removeprefix(GITHUB_API_ORIGIN)
        self.calls.append((method, path, json.loads(body) if body else None))
        routes = {
            ("GET", "/app"): self.app,
            ("GET", "/app/installations/23"): {
                "id": 23,
                "app_id": 17,
                "app_slug": "coordinator",
                "suspended_at": None,
            },
            ("POST", "/app/installations/23/access_tokens"): self.envelope,
            ("GET", "/users/coordinator%5Bbot%5D"): self.bot,
            ("GET", "/repos/owner/repo"): self.repo,
            ("GET", "/repos/owner/repo/pulls/41"): self.pr,
            ("GET", "/repos/owner/repo/git/ref/heads/main"): self.ref,
            ("PUT", "/repos/owner/repo/pulls/41/merge"): self.result,
            ("GET", f"/repos/owner/repo/git/commits/{RESULT}"): self.commit,
            ("DELETE", "/installation/token"): {},
        }
        value = self.overrides.get((method, path), routes[(method, path)])
        if isinstance(value, Exception):
            raise value
        return HTTPResponse(200, {}, json.dumps(value).encode(), url)

    @property
    def mutations(self):
        return [call for call in self.calls if call[0] not in {"GET"}]


def transport(sender):
    return PullIntegrationTransport(
        target(),
        private_key_pem=KEY,
        sender=sender,
        jwt_encoder=lambda *_: "jwt-test-secret",
        clock=lambda: NOW,
    )


def test_integration_pins_the_head_and_verifies_reviewed_parents():
    sender = Sender()
    publisher = transport(sender)
    publisher.open_publisher()
    outcome = publisher.integrate(commit_message=MESSAGE)
    publisher.close_publisher()

    assert outcome == {
        "sha": RESULT,
        "parents": [BASE, HEAD],
        "pr_number": 41,
        "head_sha": HEAD,
        "base_sha": BASE,
        "base_ref": "main",
    }
    # Exactly one mutation of the pull request, with the reviewed head pinned.
    put = [call for call in sender.calls if call[0] == "PUT"]
    assert put == [
        (
            "PUT",
            "/repos/owner/repo/pulls/41/merge",
            {"sha": HEAD, "merge_method": "merge", "commit_message": MESSAGE},
        )
    ]
    mint = next(call for call in sender.calls if call[1].endswith("access_tokens"))
    assert mint[2] == {
        "repository_ids": [123],
        "permissions": dict(PULL_INTEGRATION_PERMISSIONS),
    }
    assert sender.calls[-1][:2] == ("DELETE", "/installation/token")
    assert publisher.cleanup_state == "completed"
    assert TOKEN not in json.dumps(outcome)


def test_second_integration_is_refused_rather_than_retried():
    sender = Sender()
    publisher = transport(sender)
    publisher.open_publisher()
    publisher.integrate(commit_message=MESSAGE)
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_already_attempted"
    assert len([call for call in sender.calls if call[0] == "PUT"]) == 1


def test_attempt_is_recorded_before_the_request_so_a_lost_response_is_not_retried():
    sender = Sender()
    sender.overrides[("PUT", "/repos/owner/repo/pulls/41/merge")] = OSError("connection reset")
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(Exception):
        publisher.integrate(commit_message=MESSAGE)
    assert publisher.integration_attempted is True
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_already_attempted"


@pytest.mark.parametrize(
    "mutation",
    ["head_moved", "base_moved", "closed", "merged", "draft"],
)
def test_a_moved_or_ineligible_target_refuses_before_any_mutation(mutation):
    sender = Sender()
    if mutation == "head_moved":
        sender.pr["head"]["sha"] = "e" * 40
    elif mutation == "base_moved":
        sender.ref["object"]["sha"] = "f" * 40
    elif mutation == "closed":
        sender.pr["state"] = "closed"
    elif mutation == "merged":
        sender.pr["merged"] = True
    elif mutation == "draft":
        sender.pr["draft"] = True
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_target_moved"
    # Minting is the only mutation that may precede the refusal.
    assert [call[:2] for call in sender.mutations] == [
        ("POST", "/app/installations/23/access_tokens")
    ]


@pytest.mark.parametrize(
    "state",
    [
        ("mergeable", False),
        ("mergeable", None),
        ("mergeable_state", "dirty"),
        ("mergeable_state", "unknown"),
        ("mergeable_state", "behind"),
    ],
)
def test_an_unclean_pull_request_is_refused(state):
    key, value = state
    sender = Sender()
    sender.pr[key] = value
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_not_clean"
    assert not [call for call in sender.calls if call[0] == "PUT"]


@pytest.mark.parametrize(
    "parents",
    [
        pytest.param([{"sha": HEAD}, {"sha": BASE}], id="reversed"),
        pytest.param([{"sha": BASE}], id="single"),
        pytest.param([{"sha": BASE}, {"sha": "e" * 40}], id="unreviewed-head"),
        pytest.param([{"sha": "e" * 40}, {"sha": HEAD}], id="unreviewed-base"),
        pytest.param([], id="none"),
    ],
)
def test_parents_other_than_the_reviewed_pair_halt_for_reconciliation(parents):
    """The integration already happened; the wrong parents must not read as success."""
    sender = Sender()
    sender.commit = {"sha": RESULT, "parents": parents}
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_parents_unreviewed"


@pytest.mark.parametrize(
    "response",
    [
        pytest.param({"merged": False, "sha": RESULT}, id="not-merged"),
        pytest.param({"merged": True, "sha": "short"}, id="malformed-sha"),
        pytest.param({"merged": True}, id="missing-sha"),
        pytest.param({"sha": RESULT}, id="missing-flag"),
    ],
)
def test_an_unconfirmed_response_is_not_treated_as_success(response):
    sender = Sender()
    sender.result = response
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_unconfirmed"


def test_the_credential_is_revoked_even_when_the_integration_fails():
    sender = Sender()
    sender.pr["mergeable_state"] = "dirty"
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError):
        publisher.integrate(commit_message=MESSAGE)
    publisher.close_publisher()
    assert sender.calls[-1][:2] == ("DELETE", "/installation/token")
    assert publisher.cleanup_state == "completed"


@pytest.mark.parametrize(
    "path",
    [
        "/repos/owner/repo/pulls/42",
        "/repos/owner/repo/issues/41/comments",
        "/repos/owner/repo/git/refs",
        "/repos/owner/repo/contents/README.md",
        "/repos/other/repo/pulls/41",
    ],
)
def test_reads_outside_the_bound_target_are_not_reachable(path):
    sender = Sender()
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher._get(path)
    assert error.value.code == "github_request_not_allowed"


def test_integration_before_verification_is_refused():
    publisher = transport(Sender())
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_publisher_unverified"


@pytest.mark.parametrize("message", ["", "   ", "\n", None, 7])
def test_an_empty_or_non_string_message_is_refused(message):
    sender = Sender()
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=message)
    assert error.value.code == "pull_integration_invalid_message"
    assert not [call for call in sender.calls if call[0] == "PUT"]


def test_a_wrongly_scoped_token_is_still_revoked():
    sender = Sender()
    sender.envelope["permissions"] = {"contents": "write", "metadata": "read"}
    publisher = transport(sender)
    with pytest.raises(GitHubError):
        publisher.open_publisher()
    publisher.close_publisher()
    assert sender.calls[-1][:2] == ("DELETE", "/installation/token")


def test_production_default_sender_is_the_bounded_transport():
    """Without an explicit sender this profile must not fall through.

    The default urllib sender does not enforce the bounded read the way
    BoundedGitHubSender does, so a trickled response body can outlast the
    stated timeout and delay reconciliation and revocation.
    """
    from agentic_task.github_app import BoundedGitHubSender

    publisher = PullIntegrationTransport(
        target(),
        private_key_pem=KEY,
        jwt_encoder=lambda *_: "jwt-test-secret",
        clock=lambda: NOW,
    )
    try:
        assert isinstance(publisher._sender, BoundedGitHubSender)
    finally:
        publisher.close()


def test_a_readback_commit_for_another_object_is_not_confirmation():
    sender = Sender()
    sender.commit = {"sha": "e" * 40, "parents": [{"sha": BASE}, {"sha": HEAD}]}
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_unconfirmed"
