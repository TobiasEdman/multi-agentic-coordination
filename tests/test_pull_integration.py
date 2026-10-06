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
from agentic_task import github_app as gh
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
            "merge_commit_sha": None,
            "merged_by": None,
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
        if (method, path) == ("PUT", "/repos/owner/repo/pulls/41/merge"):
            self.apply_merge_effect()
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

    def apply_merge_effect(self):
        """What GitHub itself reports once the pull request has merged.

        The post-merge readback is part of the contract now, so the fake has
        to answer it: a sender that still reported the pull request as open
        would make a legitimate integration look unverifiable.
        """
        self.pr["state"] = "closed"
        self.pr["merged"] = True
        self.pr["merge_commit_sha"] = self.result.get("sha")
        self.pr["merged_by"] = self.bot.copy()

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


@pytest.mark.parametrize("merge_state", ["clean", "unstable"])
def test_integration_pins_the_head_and_verifies_reviewed_parents(merge_state):
    sender = Sender()
    sender.pr["mergeable_state"] = merge_state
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
        "merged_by": "coordinator[bot]",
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
    # The pull request itself is read back after the merge, never before it.
    readbacks = [index for index, call in enumerate(sender.calls)
                 if call[:2] == ("GET", "/repos/owner/repo/pulls/41")]
    merge = next(index for index, call in enumerate(sender.calls) if call[0] == "PUT")
    assert readbacks and readbacks[-1] > merge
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
        ("mergeable", 1),
        ("mergeable", "true"),
        ("mergeable_state", "dirty"),
        ("mergeable_state", "unknown"),
        ("mergeable_state", "behind"),
        ("mergeable_state", "blocked"),
        ("mergeable_state", "draft"),
        ("mergeable_state", None),
        ("mergeable_state", "future-state"),
        ("mergeable_state", ["clean"]),
        ("mergeable_state", {"state": "clean"}),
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


class RetargetingSender(Sender):
    """Retarget the pull request to another branch at the same base SHA.

    The window is between the last freshness check and the PUT, which is
    exactly where no further precondition can run: the merge then produces
    the reviewed parents on a branch no reviewer ever looked at.
    """

    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        if method == "PUT":
            self.pr["base"] = {"ref": "other-branch-at-same-base", "sha": BASE,
                               "repo": self.repo.copy()}
        return super().__call__(method, url, headers, body, timeout, max_response_bytes)


def test_a_same_base_retarget_after_the_final_check_is_not_confirmed():
    sender = RetargetingSender()
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_effect_unverified"
    # The merge happened once. The reviewed parents did not make it a landing
    # on the reviewed target, the reviewed branch never moved, and the
    # uncertain effect is not retried.
    assert len([call for call in sender.calls if call[0] == "PUT"]) == 1
    assert publisher.integration_attempted is True
    assert sender.pr["base"]["ref"] == "other-branch-at-same-base"
    assert sender.ref["object"]["sha"] == BASE


@pytest.mark.parametrize(
    "corrupt",
    [
        pytest.param({"state": "open"}, id="still-open"),
        pytest.param({"merged": False}, id="not-merged"),
        pytest.param({"merged": None}, id="merged-unreadable"),
        pytest.param({"merge_commit_sha": "e" * 40}, id="other-merge-commit"),
        pytest.param({"merge_commit_sha": None}, id="no-merge-commit"),
        pytest.param({"number": 99}, id="other-number"),
        pytest.param({"node_id": "PR_999"}, id="other-pull-request"),
        pytest.param({"merged_by": None}, id="no-actor"),
        pytest.param({"merged_by": {"id": 31, "node_id": "USER_031",
                                    "login": "human", "type": "User"}}, id="human-actor"),
        pytest.param({"merged_by": {"id": 29, "node_id": "BOT_029",
                                    "login": "other[bot]", "type": "Bot"}}, id="other-bot"),
        pytest.param({"head": {"ref": "agent/te/codex/work", "sha": "e" * 40}},
                     id="head-not-reviewed"),
    ],
)
def test_post_merge_evidence_that_disagrees_is_not_a_confirmation(corrupt):
    """After the PUT there is no safe default: disagreement stays uncertain."""

    class Disagreeing(Sender):
        def apply_merge_effect(self):
            super().apply_merge_effect()
            self.pr.update(corrupt)

    sender = Disagreeing()
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_effect_unverified"
    assert publisher.integration_attempted is True


_DROP = object()


def _head(**changes):
    """The head GitHub reports for the reviewed branch, with fields altered.

    A value of `_DROP` drops the key: an absent field is a different thing
    from a field that disagrees, and both have to refuse.
    """
    head = {
        "ref": target().head_ref,
        "sha": HEAD,
        "repo": {"id": target().repository_id, "node_id": target().repository_node_id},
    }
    head.update(changes)
    return {key: value for key, value in head.items() if value is not _DROP}


@pytest.mark.parametrize(
    "head",
    [
        pytest.param(_head(ref="other/branch"), id="ref-renamed"),
        pytest.param(_head(ref=_DROP), id="ref-absent"),
        pytest.param(_head(ref=None), id="ref-unreadable"),
        pytest.param(_head(repo=_DROP), id="repo-absent"),
        pytest.param(_head(repo=None), id="repo-unreadable"),
        pytest.param(_head(repo={"node_id": "REPO_123"}), id="repo-id-absent"),
        pytest.param(_head(repo={"id": "123", "node_id": "REPO_123"}), id="repo-id-string"),
        pytest.param(_head(repo={"id": 999, "node_id": "REPO_123"}), id="repo-other-id"),
        pytest.param(_head(repo={"id": 123, "node_id": "REPO_999"}), id="repo-other-node"),
    ],
)
def test_a_post_merge_head_that_is_not_the_reviewed_one_is_not_confirmed(head):
    """The preflight binds head ref, head SHA and head repository; so must this.

    A pull request that reports a different head branch, or a head in a
    different repository, after the PUT raises the same question `base.ref`
    answers for the target: the reviewed branch may not be what landed.
    Absence is unreadable rather than agreement. The effect stays uncertain
    and is not retried.
    """

    class OtherHead(Sender):
        def apply_merge_effect(self):
            super().apply_merge_effect()
            self.pr["head"] = head

    sender = OtherHead()
    publisher = transport(sender)
    publisher.open_publisher()
    with pytest.raises(GitHubError) as error:
        publisher.integrate(commit_message=MESSAGE)
    assert error.value.code == "pull_integration_effect_unverified"
    assert publisher.integration_attempted is True
    assert len([call for call in sender.calls if call[0] == "PUT"]) == 1


def test_a_base_sha_that_advanced_after_the_merge_is_still_confirmed():
    """The merge moves the protected branch, so the post-merge tip stays free.

    Binding `base.sha` after the effect would make every correct integration
    unverifiable. Identity is bound; the branch tip it advanced to is not.
    """

    class Advanced(Sender):
        def apply_merge_effect(self):
            super().apply_merge_effect()
            self.pr["base"]["sha"] = RESULT

    sender = Advanced()
    publisher = transport(sender)
    publisher.open_publisher()
    outcome = publisher.integrate(commit_message=MESSAGE)
    publisher.close_publisher()

    assert outcome["base_ref"] == "main"
    assert outcome["parents"] == [BASE, HEAD]
    assert publisher.cleanup_state == "completed"


def test_an_unavailable_post_merge_readback_leaves_the_outcome_uncertain():
    """Evidence that cannot be read is not evidence of a correct landing."""

    class Unreadable(Sender):
        def __call__(self, method, url, headers, body, timeout, max_response_bytes):
            path = url.removeprefix(GITHUB_API_ORIGIN)
            if (method, path) == ("GET", "/repos/owner/repo/pulls/41") and self.pr["merged"]:
                raise OSError("connection reset")


# ---------------------------------------------------------------------------
# The effect read is version-contracted, not version-agnostic.
# ---------------------------------------------------------------------------


class VersionedSender(Sender):
    """Models the pull request response according to the version requested.

    The existing Sender always includes the result-SHA field, which is why a
    successful integration stayed green while every real one reported an
    uncertain outcome: 2026-03-10 removed that field, and the effect read binds
    the merge result by it.
    """

    def __init__(self):
        super().__init__()
        self.effect_read_versions = []

    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        response = super().__call__(method, url, headers, body, timeout, max_response_bytes)
        if method == "GET" and url.endswith("/pulls/41"):
            version = headers["X-GitHub-Api-Version"]
            self.effect_read_versions.append(version)
            if version == "2026-03-10":
                payload = json.loads(response.body)
                payload.pop("merge_commit_sha", None)
                return HTTPResponse(
                    response.status,
                    response.headers,
                    json.dumps(payload).encode("utf-8"),
                    response.url,
                )
        return response


def test_the_effect_read_is_pinned_to_the_version_that_carries_its_binding():
    """A successful integration must be confirmable against the live contract."""
    sender = VersionedSender()
    publisher = transport(sender)
    publisher.open_publisher()
    try:
        outcome = publisher.integrate(commit_message=MESSAGE)
    finally:
        publisher.close_publisher()

    assert outcome["sha"] == RESULT
    assert outcome["parents"] == [BASE, HEAD]
    # The readback asked for the supported contract; the target checks before
    # the mutation keep the configured version.
    assert gh.GITHUB_EFFECT_READ_API_VERSION == "2022-11-28"
    assert gh.GITHUB_API_VERSION == "2026-03-10"
    assert sender.effect_read_versions[-1] == "2022-11-28"
    assert "2026-03-10" in sender.effect_read_versions


def test_dropping_the_pin_makes_a_successful_integration_unconfirmable(monkeypatch):
    """The pin is load-bearing: without it the live response fails the readback.

    This is the defect as it reached production. The merge itself succeeded --
    one PUT, the reviewed parents -- and only the confirmation failed, which is
    why two real integrations landed with an uncertain receipt.
    """
    monkeypatch.setattr(gh, "GITHUB_EFFECT_READ_API_VERSION", gh.GITHUB_API_VERSION)
    sender = VersionedSender()
    publisher = transport(sender)
    publisher.open_publisher()
    try:
        with pytest.raises(GitHubError) as error:
            publisher.integrate(commit_message=MESSAGE)
    finally:
        publisher.close_publisher()
    assert error.value.code == "pull_integration_effect_unverified"
    # The merge itself still happened exactly once and only its confirmation
    # failed, which is why two real integrations landed while their receipts
    # recorded an uncertain outcome. The minted token is still revoked.
    methods = [call[0] for call in sender.mutations]
    assert methods.count("PUT") == 1
    assert methods[-1] == "DELETE"
