"""The production command, gate scorer and App transport share one CI contract."""
from datetime import datetime, timedelta, timezone

import pytest

from agentic_task import github_app as gh, pull_integration as command
from test_pull_integration import BASE, HEAD, KEY, NOW, RESULT, Sender
from test_pull_integration_command import _run, wired as wired

_REAL_GATE = command.cp.merge_gate_reading
LIVE = "e" * 40


@pytest.fixture
def required_ci(wired, monkeypatch):
    sender = Sender()
    sender.pr["mergeable_state"] = "unstable"
    sender.ref["object"]["sha"] = LIVE
    sender.commit["parents"] = [{"sha": LIVE}, {"sha": HEAD}]
    wired["pr"]["headRefName"] = sender.pr["head"]["ref"]
    wired["app_comments"][0]["slug"] = "coordinator"
    monkeypatch.setattr(command, "_COORDINATOR_SLUG", "coordinator")
    monkeypatch.setattr(command, "_BOT_LOGIN", "coordinator[bot]")
    now = datetime.fromtimestamp(NOW, timezone.utc)
    wired["verdict"]["durable_ts"] = (now - timedelta(minutes=1)).isoformat()
    wired["verdict"]["durable_ref"] = "https://github.com/owner/repo/pull/41#issuecomment-1"
    snapshot = {
        "head_sha": HEAD, "base_ref_name": "main", "base_sha": LIVE,
        "mergeable": "MERGEABLE", "review_decision": "", "later_blocks": 0,
        "open_declared_gates": [], "merger_runtime": "claude",
        "read_at": now.isoformat(),
        "checks": [{"name": "test", "bucket": "pass"},
                   {"name": "advisory", "bucket": "skipping"}],
        "required_contexts": [{"context": "test", "app_id": 15368}],
        "check_producers": {"test": [15368]},
        "base_carry_forward": {
            "from": BASE, "to": LIVE, "status": "ahead", "bases": [LIVE],
            "base_paths_changed": ["docs/other.md"], "pr_paths": ["docs/change.md"],
            "merge_ref_sha": "f" * 40, "merge_ref_parents": [LIVE, HEAD],
            "merge_ref_check_runs": [{"name": "test", "status": "completed",
                                      "conclusion": "success", "app_id": 15368}],
        },
    }
    # Substitute only external identity/read I/O; keep production gate scoring
    # and the real transport, including its target, mutation and effect checks.
    credential = {"runtime": "claude", "app_id": "17", "private_key_file": "/unused"}
    monkeypatch.setattr(command.cp, "reviewer_credential", lambda *args: credential)
    monkeypatch.setattr(command.cp, "authenticate_runtime", lambda *args: None)
    monkeypatch.setattr(command.cp, "verify_durable_verdict", lambda *args: None)
    monkeypatch.setattr(command.cp, "authenticated_gates", lambda *args: [])
    monkeypatch.setattr(command.cp, "gh_jit_snapshot", lambda *args: snapshot)
    monkeypatch.setattr(command.cp, "merge_gate_reading",
                        lambda verdict, cred: _REAL_GATE(verdict, cred, now=now))

    def real_transport(target, *, private_key_pem):
        assert private_key_pem == b"key-not-for-output"
        return gh.PullIntegrationTransport(target, private_key_pem=KEY, sender=sender,
                                           jwt_encoder=lambda *_: "test-jwt", clock=lambda: NOW)

    monkeypatch.setattr(command, "PullIntegrationTransport", real_transport)
    allowed, failures, _ = command.cp.merge_gate_reading(wired["verdict"], credential)
    assert allowed and failures == []  # Every negative starts from a valid gate.
    return wired, snapshot, sender


@pytest.mark.parametrize("merge_state", ["clean", "unstable"])
def test_production_integration_honors_required_ci_with_advisory_skip(required_ci, merge_state):
    state, _, sender = required_ci
    sender.pr["mergeable_state"] = merge_state
    receipt = _run(state)
    assert receipt["integration"] == "confirmed"
    assert receipt["cleanup"] == "completed"
    assert receipt["carried_forward_from"] == BASE
    assert receipt["result"]["sha"] == RESULT
    assert receipt["result"]["parents"] == [LIVE, HEAD]
    assert len([call for call in sender.calls if call[0] == "PUT"]) == 1
    assert sender.calls[-1][:2] == ("DELETE", "/installation/token")


@pytest.mark.parametrize("broken", ["head-missing", "head-failed", "head-cancelled", "head-wrong-app",
                                   "merge-missing", "merge-failed", "merge-wrong-app",
                                   "stale-parents", "later-block"])
def test_unstable_never_excuses_required_evidence_or_block(required_ci, broken):
    state, snapshot, sender = required_ci
    carry = snapshot["base_carry_forward"]
    if broken == "head-missing":
        snapshot["checks"] = snapshot["checks"][1:]
    elif broken == "head-failed":
        snapshot["checks"][0]["bucket"] = "fail"
    elif broken == "head-cancelled":
        snapshot["checks"][0]["bucket"] = "cancel"
    elif broken == "head-wrong-app":
        snapshot["check_producers"]["test"] = [999]
    elif broken == "merge-missing":
        carry["merge_ref_check_runs"] = []
    elif broken == "merge-failed":
        carry["merge_ref_check_runs"][0]["conclusion"] = "failure"
    elif broken == "merge-wrong-app":
        carry["merge_ref_check_runs"][0]["app_id"] = 999
    elif broken == "stale-parents":
        carry["merge_ref_parents"] = [BASE, HEAD]
    else:
        snapshot["later_blocks"] = 1
    with pytest.raises(command.IntegrationRefused, match="merge gate refused") as error:
        _run(state)
    expected = ("review-decision" if broken == "later-block" else
                "tuple-unchanged" if broken.startswith("merge-") or broken == "stale-parents"
                else "ci-terminal-green")
    assert expected in str(error.value)
    assert sender.calls == []  # No token mint and no merge request.
    assert not state["receipt"].exists()
