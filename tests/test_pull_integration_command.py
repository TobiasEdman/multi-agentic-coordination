from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_task import pull_integration as command
from agentic_task.github_integration import GitHubError

HEAD = "a" * 40
BASE = "b" * 40
RESULT = "d" * 40
OWNER, REPO, PULL = "owner", "repo", 41


def _verdict(**extra):
    verdict = {
        "work_object": f"{OWNER}/{REPO}#{PULL}",
        "head_sha": HEAD,
        "base_ref_name": "main",
        "base_sha": BASE,
        "decision": "PASS",
        "reviewer_runtime": "claude",
        "author_runtime": "codex",
    }
    verdict.update(extra)
    return verdict


class FakeTransport:
    """Records lifecycle order; never touches the network."""

    instances: list["FakeTransport"] = []

    def __init__(self, target, *, private_key_pem):
        self.target = target
        self.events: list[str] = []
        self.integration_attempted = False
        self.cleanup_state = "not_needed"
        self.raise_on_integrate: GitHubError | None = None
        FakeTransport.instances.append(self)

    def open_publisher(self):
        self.events.append("open")

    def integrate(self, *, commit_message):
        self.events.append("integrate")
        self.integration_attempted = True
        if self.raise_on_integrate is not None:
            raise self.raise_on_integrate
        self.commit_message = commit_message
        return {
            "sha": RESULT,
            "parents": [BASE, HEAD],
            "pr_number": PULL,
            "head_sha": HEAD,
            "base_sha": BASE,
            "base_ref": "main",
        }

    def close_publisher(self):
        self.events.append("close")
        self.cleanup_state = "completed"


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """Everything green: a PASS, an allowing gate, an open matching pull request."""
    FakeTransport.instances.clear()
    state = {
        "verdict": _verdict(),
        "gate": (True, []),
        "pr": {
            "id": "PR_041",
            "number": PULL,
            "headRefName": "agent/te/codex/x",
            "headRefOid": HEAD,
            "baseRefName": "main",
            "baseRefOid": BASE,
            "state": "OPEN",
            "isDraft": False,
        },
        "app_comments": [{"id": 17, "node_id": "APP_017", "slug": "multi-agentic-coordinator"}],
    }
    monkeypatch.setattr(
        command.cp, "latest_pass_verdict", lambda work_object, runtime: state["verdict"]
    )
    monkeypatch.setattr(command.cp, "run_merge_gate", lambda verdict, credential: state["gate"])
    monkeypatch.setattr(
        command.cp, "reviewer_credential", lambda runtime, home=None: {"runtime": runtime}
    )
    monkeypatch.setattr(command, "_app_identity", lambda home: (17, 23, b"key-not-for-output"))
    monkeypatch.setattr(command, "PullIntegrationTransport", FakeTransport)

    def gh_read(args, *, timeout=30):
        joined = " ".join(args)
        if joined.startswith("pr view"):
            return state["pr"]
        if "users/" in joined:
            return {"id": 29, "node_id": "BOT_029"}
        if "/comments" in joined:
            return state["app_comments"]
        return {"id": 123, "node_id": "REPO_123"}

    monkeypatch.setattr(command, "_gh_read", gh_read)
    state["receipt"] = tmp_path / "receipts" / "integrate.json"
    return state


def _run(state, **extra):
    return command.integrate(
        owner=OWNER,
        repository=REPO,
        pull=PULL,
        reviewer_runtime="claude",
        receipt_path=state["receipt"],
        home=Path("/nonexistent-home"),
        **extra,
    )


def test_a_reviewed_pull_request_is_integrated_and_the_receipt_records_it(wired):
    receipt = _run(wired)
    transport = FakeTransport.instances[-1]

    assert transport.events == ["open", "integrate", "close"]
    assert receipt["integration"] == "confirmed"
    assert receipt["result"]["parents"] == [BASE, HEAD]
    assert receipt["cleanup"] == "completed"
    assert receipt["gate_allowed"] is True
    # The reviewed tuple, not the caller's arguments, binds the mutation.
    assert transport.target.head_sha == HEAD and transport.target.base_sha == BASE
    assert "claude" in transport.commit_message
    written = json.loads(wired["receipt"].read_text())
    assert written["integration"] == "confirmed"
    assert "key-not-for-output" not in json.dumps(written)


def test_an_existing_receipt_stops_a_second_run(wired):
    _run(wired)
    with pytest.raises(command.IntegrationRefused, match="receipt already exists"):
        _run(wired)
    # The second run must not have constructed a transport at all.
    assert len(FakeTransport.instances) == 1


def test_a_refusing_gate_stops_before_anything_is_minted(wired):
    wired["gate"] = (False, ["review-decision"])
    with pytest.raises(command.IntegrationRefused, match="merge gate refused"):
        _run(wired)
    assert FakeTransport.instances == []
    written = json.loads(wired["receipt"].read_text()) if wired["receipt"].exists() else {}
    assert written == {}


def test_a_reviewer_integrating_its_own_authorship_is_refused(wired):
    wired["verdict"] = _verdict(author_runtime="claude")
    with pytest.raises(command.IntegrationRefused, match="independence is runtime-level"):
        _run(wired)
    assert FakeTransport.instances == []


@pytest.mark.parametrize(
    "field,value,message",
    [
        ("headRefOid", "e" * 40, "live head differs"),
        ("baseRefName", "other", "live base branch differs"),
        ("state", "CLOSED", "not open"),
        ("isDraft", True, "draft"),
    ],
)
def test_a_target_that_no_longer_matches_the_review_is_refused(wired, field, value, message):
    wired["pr"][field] = value
    with pytest.raises(command.IntegrationRefused, match=message):
        _run(wired)
    assert FakeTransport.instances == []


def test_a_failed_integration_records_uncertainty_rather_than_refusal(wired):
    """A mutation that was attempted and then failed is not the same as one refused."""
    monkey = FakeTransport

    class Failing(monkey):
        def integrate(self, *, commit_message):
            self.events.append("integrate")
            self.integration_attempted = True
            raise GitHubError("pull_integration_unconfirmed")

    FakeTransport.instances.clear()
    import agentic_task.pull_integration as module

    module.PullIntegrationTransport = Failing
    try:
        with pytest.raises(GitHubError):
            _run(wired)
    finally:
        module.PullIntegrationTransport = FakeTransport
    written = json.loads(wired["receipt"].read_text())
    assert written["integration"] == "uncertain"
    assert written["error"] == "pull_integration_unconfirmed"
    assert written["cleanup"] == "completed"


def test_intent_is_persisted_before_the_mutation(wired, monkeypatch):
    """A lost response must leave evidence that an attempt was made."""
    seen: list[str] = []

    class Recording(FakeTransport):
        def integrate(self, *, commit_message):
            seen.append(json.loads(wired["receipt"].read_text())["integration"])
            return super().integrate(commit_message=commit_message)

    monkeypatch.setattr(command, "PullIntegrationTransport", Recording)
    _run(wired)
    assert seen == ["attempted"]


def test_a_protocol_failure_in_the_preconditions_is_a_refusal_not_uncertainty(wired, monkeypatch):
    """Nothing is minted before the gate, so nothing can be in an unknown state.

    Reporting a missing PASS as an integration that did not confirm would send
    an operator looking for state that was never created. Found by running the
    command against a live pull request with no canonical PASS; every fake-based
    test passed while it was wrong.
    """

    def no_pass(work_object, runtime):
        raise command.cp.ProtocolError(f"no canonical PASS by {runtime} for {work_object}")

    monkeypatch.setattr(command.cp, "latest_pass_verdict", no_pass)
    with pytest.raises(command.IntegrationRefused, match="precondition not met"):
        _run(wired)
    assert FakeTransport.instances == []


def test_a_refusing_gate_reported_as_a_protocol_error_is_also_a_refusal(wired, monkeypatch):
    def refusing(verdict, credential):
        raise command.cp.ProtocolError("durable verdict is an edited trusted carrier")

    monkeypatch.setattr(command.cp, "run_merge_gate", refusing)
    with pytest.raises(command.IntegrationRefused, match="precondition not met"):
        _run(wired)
    assert FakeTransport.instances == []


@pytest.mark.parametrize(
    "comments,message",
    [
        pytest.param([], "no App-authored comment", id="none"),
        pytest.param(
            [{"id": 99, "node_id": "OTHER", "slug": "multi-agentic-coordinator"}],
            "no comment authored by the configured Coordinator App",
            id="other-app",
        ),
        pytest.param(
            [
                {"id": 17, "node_id": "APP_017", "slug": "multi-agentic-coordinator"},
                {"id": 17, "node_id": "DIFFERENT", "slug": "multi-agentic-coordinator"},
            ],
            "disagree about the App node id",
            id="disagreeing",
        ),
    ],
)
def test_the_app_identity_must_come_from_a_comment_the_app_authored(wired, comments, message):
    """GET /apps/{slug} needs App-JWT auth, so the identity is read elsewhere.

    Found on the first live run: the command refused outright because a
    read-only user token cannot reach that endpoint at all.
    """
    wired["app_comments"] = comments
    with pytest.raises(command.IntegrationRefused, match=message):
        _run(wired)
    assert FakeTransport.instances == []
