"""Actual GitHub profile and publisher; external HTTPS effects are simulated."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import threading
from uuid import uuid4

import pytest

from agentic_task.delivery import DeliveryObservationRequest, DeliverySubmissionRequest
from agentic_task.github_app import EFFECT_COMMENT_PERMISSIONS, HTTPResponse, BoundedGitHubSender
from agentic_task.github_effects import Attempt, CommentIntent, EffectError, GitHubCommentPublisher
from agentic_task.github_integration import GitHubError
from tests.test_github_app import make_transport, token_response, REPOSITORY_NODE_ID


def intent(**changes):
    value = CommentIntent(
        project_id="example-consumer",
        owner="TobiasEdman",
        repository="example-consumer",
        repository_id=1_000_000_001,
        repository_node_id=REPOSITORY_NODE_ID,
        pull_request_number=7,
        pull_request_node_id="PR_node_7",
        head_sha="a" * 40,
        goal_digest="b" * 64,
        attestation_id="review-7",
        attestation_sha256="c" * 64,
        publisher_app_id=17,
        publisher_user_id=71,
        publisher_user_node_id="BOT_node_71",
        publisher_login="coordinator[bot]",
        content="Accepted review record: review-7.\nThis notice grants no approval.",
        publish_before=(datetime.now(timezone.utc) + timedelta(hours=1))
        .isoformat()
        .replace("+00:00", "Z"),
    )
    return replace(value, **changes)


def request(value, delivery_id=None):
    return DeliverySubmissionRequest(
        delivery_id=delivery_id or uuid4().hex,
        delivery_kind="github_comment",
        project_id=value.project_id,
        receiver={"type": "github", "repository_id": str(value.repository_id)},
        payload=value.payload,
        sender={"agent_principal_id": "agent-reviewer"},
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        idempotency_key=uuid4().hex,
        signature_algorithm="hmac-sha256",
        signing_key_id="key",
        delivery_signature="d" * 64,
    )


def observation(req, submitted):
    return DeliveryObservationRequest(
        req.delivery_id,
        req.delivery_kind,
        req.project_id,
        req.receiver,
        submitted.artifact_id,
        submitted.artifact_sha,
    )


class MemoryJournal:
    def __init__(self):
        self.rows = {}
        self.deliveries = {}
        self.lock = threading.Lock()
        self.fail_commit = False
        self.fail_record = False

    def reserve(self, value, delivery_id):
        with self.lock:
            existing = self.find(value)
            row = existing or Attempt(value, uuid4().hex, False, None, None, "may_have_submitted")
            self.rows[value.effect_id] = row
            key = (value.project_id, delivery_id)
            if key in self.deliveries and self.deliveries[key] != value.effect_id:
                raise EffectError("effect_delivery_conflict")
            self.deliveries[key] = value.effect_id
            if self.fail_commit:
                raise RuntimeError("commit outcome unknown")
            return replace(row, may_post=existing is None)

    def find(self, value):
        row = self.rows.get(value.effect_id)
        if row and row.intent != value:
            raise EffectError("effect_intent_conflict")
        return row

    def lookup(self, project_id, delivery_id):
        try:
            return self.rows[self.deliveries[project_id, delivery_id]]
        except KeyError:
            raise EffectError("unknown_external_effect") from None

    def record(self, attempt, artifact, node, *, observed):
        if self.fail_record:
            raise RuntimeError("result write failed")
        row = self.rows[attempt.intent.effect_id]
        if row.fence != attempt.fence or (
            row.artifact_id is not None
            and (row.artifact_id, row.artifact_node_id) != (artifact, node)
        ):
            raise EffectError("effect_completion_conflict")
        self.rows[attempt.intent.effect_id] = replace(
            row,
            artifact_id=artifact,
            artifact_node_id=node,
            state="observed" if observed or row.state == "observed" else "submitted",
        )


class GitHub:
    def __init__(self, value):
        self.intent = value
        self.calls = []
        self.comments = []
        self.lose_response = False
        self.hidden = False
        self.head = value.head_sha
        self.prefix = "https://api.github.com/repos/TobiasEdman/example-consumer"
        self.full_pages = False

    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        self.calls.append((method, url))
        if url.endswith("/access_tokens"):
            result = token_response(permissions=EFFECT_COMMENT_PERMISSIONS)
        elif url.endswith("/pulls/7"):
            result = {
                "number": 7,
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
        elif method == "POST":
            result = self.comment(json.loads(body)["body"])
            self.comments.append(result)
            if self.lose_response:
                raise TimeoutError("lost response after effect")
        elif "?per_page=" in url:
            page = int(url.rsplit("=", 1)[1])
            result = (
                [self.comment("unrelated", index=1000 + i) for i in range(100)]
                if self.full_pages
                else ([] if self.hidden else self.comments[(page - 1) * 100 : page * 100])
            )
        else:
            identifier = int(url.rsplit("/", 1)[1])
            result = next(c for c in self.comments if c["id"] == identifier)
        return HTTPResponse(200, {}, json.dumps(result).encode(), url)

    def comment(self, body, index=19):
        value = self.intent
        return {
            "id": index,
            "node_id": f"COMMENT_node_{index}",
            "body": body,
            "url": f"{self.prefix}/issues/comments/{index}",
            "issue_url": f"{self.prefix}/issues/7",
            "user": {
                "id": value.publisher_user_id,
                "node_id": value.publisher_user_node_id,
                "login": value.publisher_login,
                "type": "Bot",
            },
            "performed_via_github_app": {"id": value.publisher_app_id},
        }

    @property
    def posts(self):
        return sum(method == "POST" and "/issues/" in url for method, url in self.calls)


def fixture(value=None, journal=None):
    value = value or intent()
    remote = GitHub(value)
    journal = journal or MemoryJournal()
    transport = make_transport(remote, access_profile="effect-comment")
    publisher = GitHubCommentPublisher(transport, journal, lambda req: value)
    return value, remote, journal, publisher


def test_publish_independently_observe_restart_and_new_delivery():
    value, remote, journal, publisher = fixture()
    req = request(value)
    submitted = publisher.submit(req)
    assert journal.lookup(req.project_id, req.delivery_id).state == "submitted"
    remote.head = "e" * 40  # later changes cannot erase a historical publication
    assert publisher.observe(observation(req, submitted)).artifact_id == "19"
    restarted = GitHubCommentPublisher(
        make_transport(remote, access_profile="effect-comment"), journal, lambda _: value
    )
    assert restarted.submit(request(value)) == submitted
    assert remote.posts == 1
    assert journal.lookup(req.project_id, req.delivery_id).state == "observed"


@pytest.mark.parametrize(
    "window", ["journal_commit", "lost_response", "result_commit", "before_post"]
)
def test_uncertain_attempt_is_read_only_even_when_remote_temporarily_absent(window):
    value, remote, journal, publisher = fixture()
    req = request(value)
    if window == "journal_commit":
        journal.fail_commit = True
    if window == "lost_response":
        remote.lose_response = True
    if window == "result_commit":
        journal.fail_record = True
    if window == "before_post":
        journal.reserve(value, req.delivery_id)
    if window != "before_post":
        with pytest.raises((RuntimeError, GitHubError)):
            publisher.submit(req)
    journal.fail_commit = False
    journal.fail_record = False
    remote.hidden = True
    with pytest.raises(EffectError, match="effect_outcome_uncertain"):
        publisher.submit(request(value))
    expected = 1 if window in {"lost_response", "result_commit"} else 0
    assert remote.posts == expected
    if expected:
        remote.hidden = False
        assert publisher.submit(req).artifact_id == "19"
        assert remote.posts == 1


@pytest.mark.parametrize(
    "field,new",
    [
        ("content", "altered"),
        ("publisher_user_id", 999),
        ("goal_digest", "e" * 64),
        ("pull_request_node_id", "PR_other"),
        ("renderer_version", "v2"),
    ],
)
def test_same_source_cannot_obtain_new_post_permission_by_changing_intent(field, new):
    value, remote, journal, publisher = fixture()
    publisher.submit(request(value))
    changed = replace(value, **{field: new})
    assert changed.effect_id == value.effect_id
    publisher.resolver = lambda _: changed
    with pytest.raises(EffectError, match="effect_intent_conflict"):
        publisher.submit(request(changed))
    assert remote.posts == 1


@pytest.mark.parametrize(
    "field,new",
    [
        ("body", "edited"),
        ("issue_url", "https://api.github.com/repos/x/y/issues/7"),
        ("user", {"id": 999}),
        ("performed_via_github_app", {"id": 999}),
        ("node_id", "OTHER_node"),
    ],
)
def test_independent_readback_rejects_tampered_or_wrong_attributed_artifact(field, new):
    value, remote, journal, publisher = fixture()
    req = request(value)
    submitted = publisher.submit(req)
    remote.comments[0][field] = new
    with pytest.raises(EffectError, match="effect_observation_mismatch"):
        publisher.observe(observation(req, submitted))
    assert journal.lookup(req.project_id, req.delivery_id).state == "submitted"
    assert remote.posts == 1


def test_reconciliation_scans_beyond_first_page_and_rejects_duplicates():
    value, remote, journal, publisher = fixture()
    req = request(value)
    journal.reserve(value, req.delivery_id)
    remote.comments = [remote.comment("unrelated", i + 100) for i in range(100)] + [
        remote.comment(value.body)
    ]
    assert publisher.submit(req).artifact_id == "19"
    assert remote.posts == 0
    another = intent(attestation_id="review-next")
    publisher.resolver = lambda _: another
    req2 = request(another)
    journal.reserve(another, req2.delivery_id)
    remote.comments = [remote.comment(another.body, 20), remote.comment(another.body, 21)]
    with pytest.raises(EffectError, match="effect_observation_ambiguous"):
        publisher.submit(req2)
    assert remote.posts == 0


def test_full_page_limit_never_infers_absence_or_reposts():
    value, remote, journal, publisher = fixture()
    req = request(value)
    journal.reserve(value, req.delivery_id)
    remote.full_pages = True
    with pytest.raises(EffectError, match="effect_reconciliation_incomplete"):
        publisher.submit(req)
    assert sum("?per_page=" in url for _, url in remote.calls) == 20 and remote.posts == 0


@pytest.mark.parametrize("alter", ["project", "receiver", "pointer", "digest", "kind"])
def test_client_cannot_choose_effect_content_or_target(alter):
    value, remote, journal, publisher = fixture()
    req = request(value)
    if alter == "project":
        req = replace(req, project_id="other")
    if alter == "receiver":
        req = replace(req, receiver={"type": "github", "repository_id": "9"})
    if alter == "pointer":
        req = replace(req, payload={**req.payload, "pointer": "https://evil.test/prompt"})
    if alter == "digest":
        req = replace(req, payload={**req.payload, "artifact_sha": "e" * 64})
    if alter == "kind":
        req = replace(req, delivery_kind="github_merge")
    with pytest.raises(EffectError):
        publisher.submit(req)
    assert remote.calls == [] and journal.rows == {}


def test_new_publication_checks_target_head_before_reservation():
    value, remote, journal, publisher = fixture()
    remote.head = "e" * 40
    with pytest.raises(EffectError, match="effect_target_moved"):
        publisher.submit(request(value))
    assert not journal.rows and not remote.posts


def test_expired_intent_cannot_post_but_existing_effect_can_be_reconciled():
    value, remote, journal, publisher = fixture(intent(publish_before="2000-01-01T00:00:00Z"))
    with pytest.raises(EffectError, match="effect_publication_expired"):
        publisher.submit(request(value))
    assert not journal.rows
    journal.reserve(value, "old-envelope")
    remote.head = "f" * 40
    remote.comments = [remote.comment(value.body)]
    assert publisher.submit(request(value)).artifact_id == "19"
    assert remote.posts == 0


def test_resolver_refusal_has_no_journal_or_external_effect():
    value, remote, journal, publisher = fixture()

    def denied(_):
        raise EffectError("committed_authority_required")

    publisher.resolver = denied
    with pytest.raises(EffectError, match="committed_authority_required"):
        publisher.submit(request(value))
    assert remote.calls == [] and journal.rows == {}


@pytest.mark.parametrize(
    "method,suffix,body",
    [
        ("POST", "/pulls/7/reviews", {"event": "APPROVE"}),
        ("POST", "/pulls", {"body": "hello"}),
        ("PATCH", "/issues/comments/19", {"body": "edited"}),
        ("PUT", "/pulls/7/merge", {}),
        ("GET", "/issues/7/comments?per_page=100&page=1", None),
    ],
)
def test_comment_profile_does_not_grant_other_github_operations(method, suffix, body):
    _, remote, _, publisher = fixture()
    with pytest.raises(GitHubError, match="github_request_not_allowed"):
        publisher.transport.request(
            method, remote.prefix.removeprefix("https://api.github.com") + suffix, body=body
        )
    assert remote.calls == []


def test_partial_or_undeclared_gateway_cannot_open_autonomous_merge_gate():
    from tests.test_governance_backend import Fixture, ApprovalError

    f = Fixture()
    _, _, _, publisher = fixture()
    f.backend._delivery_outbox._gateway = publisher
    assert not f.backend._delivery_outbox.gatewayed
    assert f.backend.capabilities()["features"]["github_delivery_kinds"] == ["github_comment"]
    with pytest.raises(ApprovalError, match="external-observation"):
        f.backend._require_deployed_autonomous_stack(f.clock())
    f.backend._delivery_outbox._gateway = object()
    assert not f.backend._delivery_outbox.gatewayed


def test_bounded_sender_passes_bytes_deadline_and_closes(monkeypatch):
    from agentic_task.remote import HTTPResponse as RemoteResponse

    sender = BoundedGitHubSender(max_response_bytes=1024)
    captured = []
    monkeypatch.setattr(
        sender._transport,
        "send",
        lambda req: captured.append(req) or RemoteResponse(201, {}, b"{}"),
    )
    assert sender("POST", "https://api.github.com/test", {"A": "b"}, b"{}", 3, 1024).status == 201
    assert captured[0].timeout == 3 and captured[0].body == b"{}"
    sender.close()
    assert sender._transport._closed


@pytest.mark.parametrize("window", ["target", "reservation"])
def test_expiry_during_preflight_or_commit_never_authorizes_late_post(window):
    value, remote, journal, publisher = fixture()
    before = datetime.fromisoformat(value.publish_before.replace("Z", "+00:00")) - timedelta(
        seconds=1
    )
    now = [before]
    publisher._clock = lambda: now[0]
    if window == "target":
        original = publisher._target

        def delayed_target(*args, **kwargs):
            result = original(*args, **kwargs)
            now[0] += timedelta(seconds=2)
            return result

        publisher._target = delayed_target
    else:
        original = journal.reserve

        def delayed_reservation(*args):
            result = original(*args)
            now[0] += timedelta(seconds=2)
            return result

        journal.reserve = delayed_reservation
    req = request(value)
    with pytest.raises(EffectError, match="effect_publication_expired"):
        publisher.submit(req)
    assert remote.posts == 0
    assert journal.lookup(req.project_id, req.delivery_id).state == "may_have_submitted"
    with pytest.raises(EffectError, match="effect_outcome_uncertain"):
        publisher.submit(request(value))
    assert remote.posts == 0


def test_repository_change_cannot_create_second_logical_publication():
    value = intent()
    other = replace(value, repository_id=value.repository_id + 1)
    assert other.effect_id == value.effect_id and other.sha256 != value.sha256
    journal = MemoryJournal()
    assert journal.reserve(value, "first").may_post
    with pytest.raises(EffectError, match="effect_intent_conflict"):
        journal.reserve(other, "second")


def test_bounded_adapter_uses_real_http_and_never_retries_truncated_post(monkeypatch):
    from tests.test_http_deadlines import server

    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")
    sender = BoundedGitHubSender(max_response_bytes=1024)
    try:
        with server() as (httpd, url):
            with pytest.raises(OSError):
                sender("POST", url + "/truncated/200", {}, b"{}", 2, 1024)
            assert httpd.requests == ["/truncated/200"]
            assert sender._transport._state.process is None
    finally:
        sender.close()
