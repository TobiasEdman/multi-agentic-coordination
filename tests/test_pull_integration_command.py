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
        # The real transport pins the merge's first parent to the target's
        # base SHA, so the fake reports whatever base it was bound to.
        return {
            "sha": RESULT,
            "parents": [self.target.base_sha, HEAD],
            "pr_number": PULL,
            "head_sha": HEAD,
            "base_sha": self.target.base_sha,
            "base_ref": "main",
            "merged_by": "multi-agentic-coordinator[bot]",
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
        "gate_calls": [],
        "repo": {"default_branch": "main"},
        "branch": {"protected": True},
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

    # The gate's snapshot, as `merge_gate_reading` returns it beside the
    # decision. The default is a base that did not move.
    state["snapshot"] = {"base_sha": BASE, "base_carry_forward": None}

    def gate_reading(verdict, credential):
        state["gate_calls"].append(verdict)
        allowed, failures = state["gate"]
        return allowed, failures, state["snapshot"]

    monkeypatch.setattr(command.cp, "merge_gate_reading", gate_reading)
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
        assert "/comments" not in joined, "comments are read with every page, not here"
        # Two reads share the `repos/{slug}` path and differ only by projection.
        if "default_branch" in joined:
            return state["repo"]
        if "/branches/" in joined:
            return state["branch"]
        return {"id": 123, "node_id": "REPO_123"}

    monkeypatch.setattr(command, "_gh_read", gh_read)

    def comments(path):
        assert path == f"repos/{OWNER}/{REPO}/issues/{PULL}/comments", path
        return [{"performed_via_github_app": app} for app in state["app_comments"]]

    monkeypatch.setattr(command.cp, "_gh_json_all", comments)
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
    assert receipt["result"]["merged_by"] == "multi-agentic-coordinator[bot]"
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


@pytest.mark.parametrize("failures", [["ci-terminal-green"], []])
def test_gate_remedy_reaches_integrate_before_any_transport(wired, failures):
    wired["gate"] = (False, failures)
    with pytest.raises(command.IntegrationRefused) as refusal:
        _run(wired)
    assert "authenticated merge gate refused" in str(refusal.value)
    assert "Next:" in str(refusal.value)
    assert ("required jobs" if failures else "unspecified gate refusal") in str(refusal.value)
    assert FakeTransport.instances == []
    assert not wired["receipt"].exists()
    assert wired["gate"] == (False, failures)


def test_gate_refusal_has_exactly_one_remedy_per_cause(wired):
    wired["gate"] = (False, ["tuple-unchanged", "ci-terminal-green"])
    with pytest.raises(command.IntegrationRefused) as refusal:
        _run(wired)
    message = str(refusal.value)
    assert message.count("Next:") == 2
    assert "inspect the refusal" not in message
    assert FakeTransport.instances == []
    assert not wired["receipt"].exists()


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_closed_pr_refusal_names_author_and_preserves_completed_work(wired, state):
    wired["pr"]["state"] = state
    with pytest.raises(command.IntegrationRefused) as refusal:
        _run(wired)
    message = str(refusal.value)
    assert "pull request is not open" in message
    assert "Next: Author:" in message
    assert "stop if completed or no longer wanted" in message
    assert message.count("Next:") == 1
    assert FakeTransport.instances == []
    assert not wired["receipt"].exists()


def test_missing_branch_protection_names_operator(wired):
    wired["branch"]["protected"] = False
    with pytest.raises(command.IntegrationRefused) as refusal:
        _run(wired)
    message = str(refusal.value)
    assert "does not report live branch protection" in message
    assert "Next: Operator:" in message
    assert "authorized branch protection" in message
    assert FakeTransport.instances == []
    assert not wired["receipt"].exists()


def test_missing_review_names_reviewer_and_canonical_pass(wired, monkeypatch):
    def no_pass(work_object, runtime):
        raise command.cp.ProtocolError(f"no canonical PASS by {runtime} for {work_object}")
    monkeypatch.setattr(command.cp, "latest_pass_verdict", no_pass)
    with pytest.raises(command.IntegrationRefused) as refusal:
        _run(wired)
    message = str(refusal.value)
    assert "no canonical PASS" in message
    assert "Next: Reviewer:" in message
    assert "publish an applicable canonical PASS" in message
    assert "inspect the refusal" not in message
    assert message.count("Next:") == 1
    assert FakeTransport.instances == []
    assert not wired["receipt"].exists()


def test_a_reviewer_integrating_its_own_authorship_is_refused(wired):
    wired["verdict"] = _verdict(author_runtime="claude")
    with pytest.raises(command.IntegrationRefused, match="independence is runtime-level"):
        _run(wired)
    assert FakeTransport.instances == []


def test_a_pass_on_a_stacked_pull_request_is_not_landed_in_its_parent(wired):
    """The live case this guard exists for.

    A canonical PASS whose base is another agent's feature branch is a real
    review of a real base. Integrating it would advance that branch outside
    branch protection, invalidate its own pending review state, and report a
    `confirmed` receipt indistinguishable from a landing on the protected
    branch. The refusal has to name the remedy, because the operator's next
    question is what to do instead.
    """
    wired["verdict"] = _verdict(base_ref_name="agent/te/codex/workflow-readiness")
    wired["pr"]["baseRefName"] = "agent/te/codex/workflow-readiness"

    with pytest.raises(command.IntegrationRefused) as refusal:
        _run(wired)

    message = str(refusal.value)
    assert "is not the protected branch main" in message
    assert "land the parent pull request first" in message
    assert FakeTransport.instances == []


def test_the_target_is_checked_before_the_gate_is_consulted(wired):
    """Scope before authorization.

    A verdict about a branch that is not the integration target is not a
    verdict this command can act on at all, whatever the gate would say. The
    ordering also keeps the refusal reachable: a stacked pull request whose
    base has moved would otherwise refuse on a stale tuple and never report
    the reason that actually disqualifies it.
    """
    wired["verdict"] = _verdict(base_ref_name="agent/te/codex/workflow-readiness")
    wired["pr"]["baseRefName"] = "agent/te/codex/workflow-readiness"
    wired["gate"] = (True, [])

    with pytest.raises(command.IntegrationRefused, match="is not the protected branch"):
        _run(wired)

    assert wired["gate_calls"] == []


def test_an_unprotected_target_is_refused_while_the_control_is_off(wired):
    wired["branch"] = {"protected": False}
    with pytest.raises(command.IntegrationRefused,
                       match="does not report live branch protection"):
        _run(wired)
    assert FakeTransport.instances == [] and wired["gate_calls"] == []


@pytest.mark.parametrize(
    "branch_object",
    [
        {},  # key absent
        {"protected": None},
        {"protected": "true"},  # a truthy string is not a read boolean
        {"protected": 1},
        [],  # not an object at all
    ],
)
def test_protection_that_cannot_be_read_as_a_boolean_is_refused(wired, branch_object):
    """Absence and non-booleans are unreadable, not false and not true.

    Accepting any truthy value would let a malformed or proxied response
    authorize an integration, which is the fail-open direction.
    """
    wired["branch"] = branch_object
    with pytest.raises(command.IntegrationRefused,
                       match="does not report live branch protection"):
        _run(wired)
    assert FakeTransport.instances == []


@pytest.mark.parametrize(
    "repo_object",
    [{}, {"default_branch": None}, {"default_branch": ""}, {"default_branch": 7}, []],
)
def test_a_repository_that_does_not_name_its_default_branch_is_refused(wired, repo_object):
    wired["repo"] = repo_object
    with pytest.raises(command.IntegrationRefused,
                       match="did not report a default branch"):
        _run(wired)
    assert FakeTransport.instances == [] and wired["gate_calls"] == []


def test_the_receipt_records_the_verified_protected_target(wired):
    """A later reader has to be able to tell which branch was landed on."""
    receipt = _run(wired)
    assert receipt["protected_branch"] == "main"
    assert receipt["protected_branch_verified"] is True
    written = json.loads(wired["receipt"].read_text())
    assert written["protected_branch"] == "main"
    assert written["protected_branch_verified"] is True


def test_a_renamed_default_branch_moves_the_target_rather_than_the_check(wired):
    """The target is the repository's declaration, not the literal `main`."""
    wired["repo"] = {"default_branch": "trunk"}
    wired["verdict"] = _verdict(base_ref_name="trunk")
    wired["pr"]["baseRefName"] = "trunk"

    receipt = _run(wired)

    assert receipt["protected_branch"] == "trunk"
    assert receipt["integration"] == "confirmed"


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

    monkeypatch.setattr(command.cp, "merge_gate_reading", refusing)
    with pytest.raises(command.IntegrationRefused, match="precondition not met") as refusal:
        _run(wired)
    assert "edited trusted carrier" in str(refusal.value)
    assert "Next: Reviewer:" in str(refusal.value)
    assert FakeTransport.instances == []
    assert not wired["receipt"].exists()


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


# --- Phase 2c: the merge binds to the base the GATE read -------------------

LIVE = "e" * 40


def _carried(**extra):
    reading = {
        "from": BASE, "to": LIVE, "status": "ahead",
        "base_paths_changed": ["docs/other.md"], "pr_paths": ["src/agentic_task/x.py"],
        "merge_ref_sha": "f" * 40, "merge_ref_parents": [LIVE, HEAD],
        "merge_ref_check_runs": [{"name": "test", "status": "completed",
                                  "conclusion": "success", "app_id": 15368}],
    }
    reading.update(extra)
    return {"base_sha": LIVE, "base_carry_forward": reading}


def test_a_carried_forward_pass_lands_on_the_live_base_the_gate_read(wired):
    """The verdict names BASE; the gate allowed on LIVE. The transport must be
    bound to LIVE, or it refuses a landing the gate allowed (its first parent
    is pinned to the target's base). The receipt and the merge commit say so."""
    wired["snapshot"] = _carried()
    receipt = _run(wired)
    transport = FakeTransport.instances[-1]
    assert transport.target.head_sha == HEAD and transport.target.base_sha == LIVE
    assert receipt["integration"] == "confirmed"
    assert receipt["result"]["parents"] == [LIVE, HEAD]
    assert receipt["base_sha"] == LIVE
    assert receipt["carried_forward_from"] == BASE
    assert receipt["carry_forward"]["merge_ref_parents"] == [LIVE, HEAD]
    assert receipt["carry_forward"]["base_paths_changed"] == ["docs/other.md"]
    assert "carried forward" in transport.commit_message
    assert BASE in transport.commit_message and LIVE in transport.commit_message
    # The verdict itself is recorded unchanged: it still names the reviewed base.
    assert receipt["verdict"]["base_sha"] == BASE


def test_a_pass_on_an_unmoved_base_records_no_carry_forward(wired):
    receipt = _run(wired)
    assert receipt["base_sha"] == BASE
    assert receipt["carried_forward_from"] is None
    assert "carry_forward" not in receipt
    assert "carried forward" not in FakeTransport.instances[-1].commit_message


def test_an_allowing_gate_without_a_snapshot_is_refused_before_minting(wired):
    """Allowed and no snapshot is a contract violation between the gate and
    the integrator; refuse rather than default the base to the verdict's."""
    wired["snapshot"] = None
    with pytest.raises(command.IntegrationRefused, match="without a readable snapshot"):
        _run(wired)
    assert FakeTransport.instances == []
    assert not wired["receipt"].exists()


def test_a_refusing_gate_still_refuses_whatever_the_snapshot_says(wired):
    wired["gate"] = (False, ["tuple-unchanged"])
    wired["snapshot"] = _carried()
    with pytest.raises(command.IntegrationRefused, match="tuple-unchanged"):
        _run(wired)
    assert FakeTransport.instances == []


def test_human_approval_runs_full_gate_and_records_substitution(wired, monkeypatch):
    verdict = _verdict(reviewer_runtime="human", author_runtime="claude",
                       durable_ts="2026-10-06T05:00:00Z")
    ref = "https://github.com/owner/repo/pull/41#issuecomment-123"
    monkeypatch.setattr(command.cp, "human_approval_verdict", lambda obj, url: verdict)
    calls = []
    def gate(v, credential, **options):
        calls.append((v, credential, options))
        return True, [], wired["snapshot"]
    monkeypatch.setattr(command.cp, "merge_gate_reading", gate)
    receipt = _run(wired, human_approval_ref=ref)
    assert calls[0][2] == {"human_approval": True}
    assert calls[0][1]["runtime"] == "claude"
    assert receipt["approval_mode"] == "human"
    assert receipt["reviewer_runtime"] == "human"
    assert receipt["executing_runtime"] == "claude"
    assert receipt["cross_runtime_review_replaced"] is True
    assert receipt["human_approval_ref"] == ref
    assert receipt["human_approval_created_at"] == verdict["durable_ts"]
    message = FakeTransport.instances[-1].commit_message
    assert "Human approval replaced cross-runtime review" in message and ref in message
    assert "Reviewed by" not in message
    assert receipt["integration"] == "confirmed" and receipt["cleanup"] == "completed"


@pytest.mark.parametrize("failure", ["ci-terminal-green", "review-decision", "declared-gates"])
def test_human_approval_refusal_stops_before_transport(wired, monkeypatch, failure):
    monkeypatch.setattr(command.cp, "human_approval_verdict", lambda *args: _verdict(
        reviewer_runtime="human", author_runtime="claude", durable_ts="2026-10-06T05:00:00Z"))
    monkeypatch.setattr(command.cp, "merge_gate_reading", lambda *args, **kwargs:
                        (False, [failure], wired["snapshot"]))
    with pytest.raises(command.IntegrationRefused, match="merge gate refused"):
        _run(wired, human_approval_ref="https://github.com/owner/repo/pull/41#issuecomment-123")
    assert not FakeTransport.instances and not wired["receipt"].exists()


def test_human_approval_defensively_refuses_base_carry_forward(wired, monkeypatch):
    monkeypatch.setattr(command.cp, "human_approval_verdict", lambda *args: _verdict(
        reviewer_runtime="human", author_runtime="claude", durable_ts="2026-10-06T05:00:00Z"))
    monkeypatch.setattr(command.cp, "merge_gate_reading", lambda *args, **kwargs:
                        (True, [], {"base_sha": "e" * 40}))
    with pytest.raises(command.IntegrationRefused, match="does not carry forward"):
        _run(wired, human_approval_ref="https://github.com/owner/repo/pull/41#issuecomment-123")
    assert not FakeTransport.instances and not wired["receipt"].exists()


def test_human_approval_cli_forwards_explicit_selection(monkeypatch, tmp_path):
    from typer.testing import CliRunner
    from agentic_task.cli import app
    calls = []
    def integrate(**kwargs):
        calls.append(kwargs)
        return {"integration": "confirmed", "result": {"sha": RESULT}}
    monkeypatch.setattr(command, "integrate", integrate)
    ref = "https://github.com/owner/repo/pull/41#issuecomment-123"
    result = CliRunner().invoke(app, ["integrate", str(tmp_path), "--owner", OWNER,
        "--repo-name", REPO, "--pull", str(PULL), "--reviewer", "codex",
        "--human-approval", ref, "--receipt", str(tmp_path / "receipt.json")])
    assert result.exit_code == 0, result.output
    assert calls[0]["human_approval_ref"] == ref
    assert calls[0]["reviewer_runtime"] == "codex"
