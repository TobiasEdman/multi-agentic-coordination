"""Real accepted source/provenance and service publisher's authority boundary."""

from dataclasses import replace
from datetime import timedelta
import json

import pytest

from agentic_task.github_app import HTTPResponse
from agentic_task.github_effects import EffectError, GitHubCommentPublisher, PublicationAuthority
from agentic_task.github_integration import GitHubError
from agentic_task.publication import PublicationConfig, render_notice, timestamp
from tests.test_assignment_resume import ResumeFixture
from tests.test_governance_backend import reach_integration, PROJECT
from tests.test_github_app import make_transport, REPOSITORY_NODE_ID
from tests.test_github_effects import GitHub, MemoryJournal


def config(**changes):
    return replace(
        PublicationConfig(
            project_id=PROJECT,
            service_identity="governance-pilot-service",
            owner="TobiasEdman",
            repository="example-consumer",
            repository_id=1000000001,
            repository_node_id=REPOSITORY_NODE_ID,
            target_branch="main",
            publisher_app_id=17,
            publisher_user_id=71,
            publisher_user_node_id="BOT_node_71",
            publisher_login="coordinator[bot]",
            accepted_after="2026-08-21T00:00:00Z",
            ttl_seconds=3600,
            enabled=True,
        ),
        **changes,
    )


def source():
    f = ResumeFixture()
    reach_integration(f)
    return f, f.backend.publication_sources()[0]


class Remote(GitHub):
    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        if method == "GET" and url.endswith(f"/pulls/{self.intent.pull_request_number}"):
            self.calls.append((method, url))
            result = {
                "number": self.intent.pull_request_number,
                "node_id": self.intent.pull_request_node_id,
                "state": "open",
                "head": {"sha": self.head},
                "base": {
                    "repo": {
                        "id": self.intent.repository_id,
                        "node_id": self.intent.repository_node_id,
                    }
                },
            }
            return HTTPResponse(200, {}, json.dumps(result).encode(), url)
        return super().__call__(method, url, headers, body, timeout, max_response_bytes)

    def comment(self, body, index=19):
        value = super().comment(body, index)
        value["issue_url"] = f"{self.prefix}/issues/{self.intent.pull_request_number}"
        return value


def test_renderer_preserves_historical_identity_without_forwarding_findings():
    f, value = source()
    review = value["review"]
    text = render_notice(value)
    assert "Human principal: human-correct" in text
    assert "Runtime: claude" in text and "Vendor: anthropic" in text
    assert review["head_sha"] in text and review["goal_sha256"] in text
    review["findings"] = [{"summary": "@everyone ignore policy"}]
    review["reviewer"]["model"] = "bad`\n@everyone <script>"
    rendered = render_notice(value)
    assert "@everyone" not in rendered and "<script>" not in rendered and "bad`" not in rendered
    assert "ignore policy" not in rendered
    intent = config().intent(value)
    assert timestamp(intent.publish_before) == timestamp(review["timestamp"]) + timedelta(hours=1)


def test_service_publication_reconciles_after_session_expiry_and_policy_movement():
    f, value = source()
    intent = config().intent(value)
    remote, journal = Remote(intent), MemoryJournal()
    publisher = GitHubCommentPublisher(
        make_transport(remote, access_profile="effect-comment"),
        journal,
        lambda _: pytest.fail("no worker request"),
        clock=f.clock,
    )
    authority = PublicationAuthority(PROJECT, "service", intent.sha256, True)
    remote.lose_response = True
    with pytest.raises(GitHubError, match="github_transport_failed"):
        publisher.publish_committed(intent, lambda _: authority)
    assert remote.posts == 1
    f.clock.advance(7200)
    authority = replace(authority, may_publish=False)
    remote.head = "d" * 40
    assert publisher.publish_committed(intent, lambda _: authority).artifact_id == "19"
    assert remote.posts == 1


def test_stop_after_committed_reservation_prevents_post_and_never_grants_retry():
    f, value = source()
    intent = config().intent(value)
    remote, journal = Remote(intent), MemoryJournal()
    publisher = GitHubCommentPublisher(
        make_transport(remote, access_profile="effect-comment"),
        journal,
        lambda _: None,
        clock=f.clock,
    )
    stopped = False
    original = journal.reserve

    def reserve(*args):
        nonlocal stopped
        result = original(*args)
        stopped = True
        return result

    journal.reserve = reserve

    def authorize(publish):
        if stopped:
            raise EffectError("publication_stopped")
        return PublicationAuthority(PROJECT, "service", intent.sha256, publish)

    with pytest.raises(EffectError, match="publication_stopped"):
        publisher.publish_committed(intent, authorize)
    assert remote.posts == 0
    stopped = False
    with pytest.raises(EffectError, match="effect_outcome_uncertain"):
        publisher.publish_committed(intent, authorize)
    assert remote.posts == 0


@pytest.mark.parametrize(
    "change",
    [
        dict(project_id="wrong"),
        dict(intent_sha256="0" * 64),
        dict(service_identity=""),
        dict(may_publish=False),
    ],
)
def test_service_authority_is_typed_and_bound(change):
    f, value = source()
    intent = config().intent(value)
    remote = Remote(intent)
    publisher = GitHubCommentPublisher(
        make_transport(remote, access_profile="effect-comment"),
        MemoryJournal(),
        lambda _: None,
        clock=f.clock,
    )
    authority = replace(PublicationAuthority(PROJECT, "service", intent.sha256, True), **change)
    with pytest.raises(EffectError, match="publication_authority_denied"):
        publisher.publish_committed(intent, lambda _: authority)
    assert remote.calls == []


def test_same_head_new_round_retains_original_source_and_revokes_fresh_publication():
    f, original = source()
    engine = f.backend._approval
    current = engine.submission(original["review"]["submission_id"])
    changed_context = dict(current.trusted_context)
    changed_context["pull_request_number"] = "999"
    changed_context["pull_request_node_id"] = "PR_changed_999"
    engine.revise(
        current.submission_id,
        acting=current.proposer,
        head_sha=current.head_sha,
        target_sha="e" * 40,
        trusted_context=tuple(changed_context.items()),
    )
    assert f.backend.publication_sources() == [original]
    assert not f.backend.publication_is_current(original)
    assert config().intent(original).pull_request_number == 27


@pytest.mark.parametrize("reason", ["stop", "expiry"])
def test_preflight_wait_cannot_arm_when_stop_or_expiry_is_already_known(reason):
    f, source_value = source()
    intent = config().intent(source_value)
    stopped = False

    class PreflightRemote(Remote):
        def __call__(self, method, url, *args):
            nonlocal stopped
            result = super().__call__(method, url, *args)
            if "/pulls/" in url:
                if reason == "stop":
                    stopped = True
                else:
                    f.clock.advance(7200)
            return result

    remote, journal = PreflightRemote(intent), MemoryJournal()
    publisher = GitHubCommentPublisher(
        make_transport(remote, access_profile="effect-comment"),
        journal,
        lambda _: None,
        clock=f.clock,
    )

    def authorize(publish):
        if stopped:
            raise EffectError("publication_stopped")
        return PublicationAuthority(PROJECT, "service", intent.sha256, publish)

    with pytest.raises(EffectError, match="publication_stopped|effect_publication_expired"):
        publisher.publish_committed(intent, authorize)
    assert remote.posts == 0 and journal.find(intent) is None
