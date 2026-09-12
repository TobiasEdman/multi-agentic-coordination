"""Immutable merge sources, admission fencing and historical settlement."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_task.github_integration import (
    HistoricalMergeObservation,
)
from agentic_task.governance_backend import MergeExecutionRequest
from agentic_task.merge_recovery import (
    MergeRecoveryConfig,
    MergeRecoveryDispatcher,
    MergeRecoveryError,
    MergeRecoveryRegistry,
)
from tests.test_deployment import _merge_execution_request, _pilot_merge_gateway
from tests.test_governance_backend import (
    Fixture,
    PROJECT,
    SHA,
    assert_error,
    authorize_merge,
    reach_integration,
    record_merge,
)


ROOT = Path(__file__).parents[1]


def config() -> MergeRecoveryConfig:
    return MergeRecoveryConfig(
        project_id=PROJECT,
        service_identity="github-app:example-consumer-governance",
        owner="TobiasEdman",
        repository="example-consumer",
        repository_id=1000000001,
        repository_node_id="R_exampleConsumerPilot",
        target_branch="main",
        integration_app_id=4242,
        authorized_after="2026-08-21T00:00:00Z",
        enabled=True,
    )


def observation(source, *, observed_at="2026-08-21T12:06:00Z"):
    return HistoricalMergeObservation(
        subject=config().subject(source),
        merged_at="2026-08-21T12:00:30Z",
        observed_at=observed_at,
    )


def authorized_fixture():
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    authorized = authorize_merge(fixture, submission_id, integration)
    source = fixture.backend.merge_effect_sources()[0]
    return fixture, submission_id, integration, authorized, source


def test_source_is_historical_and_stable_after_normal_merge() -> None:
    fixture, submission_id, integration, authorized, source = authorized_fixture()

    merged = record_merge(fixture, submission_id, integration, authorized)

    assert merged["ok"] is True
    assert fixture.backend.merge_effect_sources() == [source]
    assert "used_at" not in source["authorization"]
    encoded = json.dumps(
        source["assignment_input_bundle"], sort_keys=True, separators=(",", ":")
    ).encode()
    assert source["assignment_input_bundle_sha256"] == hashlib.sha256(encoded).hexdigest()


def test_source_is_stable_after_integration_session_rebind() -> None:
    fixture, submission_id, _, _, source = authorized_fixture()
    assignment_id = source["assignment_id"]
    assignment = next(
        item
        for item in fixture.backend._approval.assignments(submission_id)
        if item.assignment_id == assignment_id
    )
    fixture.backend._approval.rebind_assignment_credential(
        submission_id,
        assignment_id,
        acting=replace(
            assignment.identity,
            session_id="session-rebound",
            credential_id="polling-credential-rebound",
        ),
        previous_credential_id=assignment.identity.credential_id,
        credential_id="assignment-credential-rebound",
    )

    assert fixture.backend.merge_effect_sources() == [source]


def test_expired_exact_effect_is_settled_without_worker_impersonation() -> None:
    fixture, submission_id, _, _, source = authorized_fixture()
    fixture.clock.advance(360)
    observed = observation(source)

    result = fixture.backend.reconcile_observed_merge(
        source,
        observed,
        service_identity="github-app:example-consumer-governance",
        settled_at=fixture.clock(),
    )

    assert result["disposition"] == "settled"
    merge = fixture.backend._approval.merge_record(submission_id)
    assert merge is not None
    assert merge.merge_commit_sha == SHA["merge"]
    assert merge.merged_at.isoformat() == "2026-08-21T12:00:30+00:00"
    audit = fixture.backend.export_state()["governance_audit"][-1]
    assert audit["event_type"] == "merge.recovered"
    assert audit["agent_principal_id"] == "github-app:example-consumer-governance"
    assert audit["human_principal_id"] is None
    assert audit["details"]["observed_at"] == observed.observed_at


def test_on_time_effect_with_delayed_response_survives_authorization_expiry() -> None:
    fixture, submission_id, integration, authorized, source = authorized_fixture()
    original_merge = fixture.gateway.merge

    def delayed_result(request):
        result = original_merge(request)
        fixture.clock.advance(301)
        return result

    fixture.gateway.merge = delayed_result
    failed = record_merge(fixture, submission_id, integration, authorized)
    assert failed["error"]["code"] == "authorization_expired"

    result = fixture.backend.reconcile_observed_merge(
        source,
        observation(source),
        service_identity="github-app:example-consumer-governance",
        settled_at=fixture.clock(),
    )

    assert result["disposition"] == "settled"
    assert fixture.backend._approval.merge_record(submission_id) is not None


def test_recovering_older_merge_preserves_latest_branch_merge() -> None:
    fixture, submission_a, integration_a, authorized_a, source_a = authorized_fixture()
    merged_a = record_merge(fixture, submission_a, integration_a, authorized_a)
    fixture.clock.advance(60)
    submission_b, _, integration_b = reach_integration(
        fixture,
        suffix="-b",
        task_id="task-2",
        head_sha=SHA["head2"],
    )
    authorized_b = authorize_merge(
        fixture,
        submission_b,
        integration_b,
        suffix="-b",
        head_sha=SHA["head2"],
    )
    merged_b = record_merge(
        fixture,
        submission_b,
        integration_b,
        authorized_b,
        request_id="record-merge-b",
    )
    latest_key = f"{PROJECT}\0main"
    assert (
        fixture.backend.export_state()["latest_merges"][latest_key] == merged_b["merge"]["merge_id"]
    )

    recovered = fixture.backend.reconcile_observed_merge(
        source_a,
        observation(source_a),
        service_identity="github-app:example-consumer-governance",
        settled_at=fixture.clock(),
    )

    assert recovered["merge_id"] == merged_a["merge"]["merge_id"]
    assert (
        fixture.backend.export_state()["latest_merges"][latest_key] == merged_b["merge"]["merge_id"]
    )


def test_later_workflow_state_keeps_observation_historical() -> None:
    fixture, submission_id, _, _, source = authorized_fixture()
    fixture.backend._approval.target_moved(submission_id, "e" * 40)

    result = fixture.backend.reconcile_observed_merge(
        source,
        observation(source),
        service_identity="github-app:example-consumer-governance",
        settled_at=fixture.clock(),
    )

    assert result == {
        "disposition": "historical",
        "reason": "historical_merge_conflict",
        "authorization_id": source["authorization_id"],
        "submission_id": submission_id,
    }
    assert fixture.backend._approval.merge_record(submission_id) is None
    assert fixture.backend.merge_effect_sources() == [source]


def test_registry_matches_every_execution_binding_and_full_claim_authority() -> None:
    fixture, _, _, _, source = authorized_fixture()
    authorization = source["authorization"]
    submission = source["submission"]
    current = fixture.backend._approval.submission(source["submission_id"])
    authority = json.loads(dict(current.trusted_context)["claim_authority_json"])
    request = MergeExecutionRequest(
        candidate_id=authorization["candidate_id"],
        repository_id=submission["repository_id"],
        target_branch=submission["target_branch"],
        head_sha=authorization["head_sha"],
        target_sha=authorization["target_sha"],
        prospective_merge_sha=authorization["prospective_merge_sha"],
        prospective_tree_sha=authorization["prospective_tree_sha"],
        staging_ref=authorization["staging_ref"],
        authorization_id=source["authorization_id"],
        goal_sha256=authorization["goal_sha256"],
        policy_version=authorization["policy_version"],
        policy_commit=authorization["policy_commit"],
        policy_hash=authorization["policy_hash"],
        required_ci_sha256=authorization["required_ci_sha256"],
        required_check_apps=tuple(map(tuple, authorization["required_check_apps"])),
        successful_check_results=tuple(map(tuple, authorization["successful_check_results"])),
        pull_request_number=authorization["pull_request_number"],
        pull_request_node_id=authorization["pull_request_node_id"],
        reviewer_system_policy_version=authorization["reviewer_system_policy_version"],
        reviewer_system_policy_sha256=authorization["reviewer_system_policy_sha256"],
        task_id=authorization["task_id"],
        coordination_metadata_paths=tuple(authorization["coordination_metadata_paths"]),
        claim_authority=authority,
        claim_authority_sha256=authorization["claim_authority_sha256"],
        submission_kind=authorization["submission_kind"],
    )

    assert MergeRecoveryRegistry._request_matches(source, request)
    assert not MergeRecoveryRegistry._request_matches(
        source, replace(request, prospective_tree_sha="f" * 40)
    )
    changed_authority = {**authority, "fencing_token": authority["fencing_token"] + 1}
    assert not MergeRecoveryRegistry._request_matches(
        source, replace(request, claim_authority=changed_authority)
    )


@pytest.mark.parametrize("lose_response", [False, True])
def test_gateway_arms_immediately_before_cas_and_never_reuses_attempt(lose_response) -> None:
    gateway, integration = _pilot_merge_gateway()
    events = []
    attempt = SimpleNamespace(may_execute=True)
    registry = SimpleNamespace(
        arm=lambda request: events.append(("arm", request.authorization_id)) or attempt,
        existing=lambda authorization_id: pytest.fail(
            f"unexpected existing lookup {authorization_id}"
        ),
        require_execution_authority=lambda _attempt: None,
        mark_returned=lambda value: events.append(("returned", value)),
    )
    gateway._merge_recovery = registry
    original = integration.merge

    def exact_cas(candidate, *, before_cas, **options):
        before_cas()
        events.append(("cas", candidate.prospective_merge_sha))
        if lose_response:
            raise RuntimeError("response lost")
        return original(candidate, **options)

    integration.merge = exact_cas
    request = replace(_merge_execution_request(), pre_cas_guard=lambda: None)
    if lose_response:
        with pytest.raises(RuntimeError, match="response lost"):
            gateway.merge(request)
        assert [event[0] for event in events] == ["arm", "cas"]
    else:
        assert gateway.merge(request).merge_commit_sha == request.prospective_merge_sha
        assert [event[0] for event in events] == ["arm", "cas", "returned"]

    events.clear()
    registry.arm = lambda _request: SimpleNamespace(may_execute=False)
    with pytest.raises(Exception, match="already exists"):
        gateway.merge(request)
    assert events == []


def test_gateway_rechecks_execution_authority_after_arm_commit() -> None:
    gateway, integration = _pilot_merge_gateway()
    events = []
    attempt = SimpleNamespace(may_execute=True)

    def deny_execution(_attempt):
        events.append("authority")
        raise MergeRecoveryError("merge_execution_authority_changed")

    registry = SimpleNamespace(
        arm=lambda _request: events.append("arm") or attempt,
        require_execution_authority=deny_execution,
    )
    gateway._merge_recovery = registry

    def exact_cas(_candidate, *, before_cas, **_options):
        before_cas()
        events.append("cas")
        return "e" * 40

    integration.merge = exact_cas

    with pytest.raises(MergeRecoveryError, match="merge_execution_authority_changed"):
        gateway.merge(replace(_merge_execution_request(), pre_cas_guard=lambda: None))
    assert events == ["arm", "authority"]


def test_gateway_rechecks_live_caller_after_journal_commit() -> None:
    gateway, integration = _pilot_merge_gateway()
    events = []
    attempt = SimpleNamespace(may_execute=True)
    gateway._merge_recovery = SimpleNamespace(
        arm=lambda _request: events.append("arm") or attempt,
        require_execution_authority=lambda _attempt: events.append("journal-authority"),
    )

    def live_guard():
        events.append("live-authority")
        raise RuntimeError("session_expired")

    def exact_cas(_candidate, *, before_cas, **_options):
        before_cas()
        events.append("cas")
        return "e" * 40

    integration.merge = exact_cas

    with pytest.raises(RuntimeError, match="session_expired"):
        gateway.merge(replace(_merge_execution_request(), pre_cas_guard=live_guard))
    assert events == ["arm", "journal-authority", "live-authority"]


def _install_guarded_fake_merge(fixture: Fixture) -> None:
    original_merge = fixture.gateway.merge

    def guarded(request):
        assert callable(request.pre_cas_guard)
        request.pre_cas_guard()
        return original_merge(replace(request, pre_cas_guard=None))

    fixture.gateway.merge = guarded


def test_pre_cas_policy_expiry_after_watcher_io_blocks_the_merge() -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    authorized = authorize_merge(fixture, submission_id, integration)
    _install_guarded_fake_merge(fixture)
    epoch = int(fixture.clock().timestamp())
    fixture.backend._service_pre_cas_guard = lambda: {
        **fixture.policy(),
        "verified_at": epoch,
        "expires_at": epoch + 1,
    }
    fixture.backend._service_final_cas_guard = lambda: None

    def delayed_watcher_authority(_claims) -> bool:
        fixture.clock.advance(2)
        return True

    fixture.backend._watcher_credential_current = delayed_watcher_authority
    rejected = record_merge(
        fixture,
        submission_id,
        integration,
        authorized,
        request_id="record-merge-policy-expired-during-authority-io",
    )

    assert_error(rejected, "invalid_policy_evidence")
    assert fixture.gateway.remote_merge_applied is False


def test_pre_cas_final_credential_check_runs_after_watcher_io() -> None:
    fixture = Fixture()
    submission_id, _, integration = reach_integration(fixture)
    authorized = authorize_merge(fixture, submission_id, integration)
    _install_guarded_fake_merge(fixture)
    epoch = int(fixture.clock().timestamp())
    events: list[str] = []
    fixture.backend._service_pre_cas_guard = lambda: {
        **fixture.policy(),
        "verified_at": epoch,
        "expires_at": epoch + 300,
    }

    def watcher_authority(_claims) -> bool:
        events.append("watcher")
        return True

    def final_credential_authority() -> None:
        events.append("final-credential")

    fixture.backend._watcher_credential_current = watcher_authority
    fixture.backend._service_final_cas_guard = final_credential_authority
    merged = record_merge(
        fixture,
        submission_id,
        integration,
        authorized,
        request_id="record-merge-final-credential-order",
    )

    assert merged["ok"] is True
    assert events == ["watcher"] * 4 + ["final-credential"]
    assert fixture.gateway.remote_merge_applied is True


def test_final_watcher_lease_check_cannot_reuse_a_denied_proof() -> None:
    fixture = Fixture(watcher_principals=("agent-correct",))
    fixture.backend._autonomous_watcher_runtimes = ("claude",)
    fixture.backend._watcher_credential_current = lambda claims: (
        claims.get("agent_principal_id") == "agent-correct"
    )

    witnesses = fixture.backend._require_deployed_autonomous_stack(
        fixture.clock(), project_id=PROJECT
    )
    unrestricted = fixture.backend._live_watcher_sessions(
        fixture.clock(), verify_credential_authority=False
    )
    restricted = fixture.backend._live_watcher_sessions(
        fixture.clock(),
        verify_credential_authority=False,
        authorized_witnesses=frozenset(witnesses),
    )

    assert {item["agent_principal_id"] for item in unrestricted} == {
        "agent-proposer",
        "agent-correct",
    }
    assert [item["agent_principal_id"] for item in restricted] == ["agent-correct"]


def test_merge_recovery_migration_preserves_attempt_history() -> None:
    migration = (ROOT / "migrations/0008_merge_effect_attempts.sql").read_text()
    for table in (
        "merge_recovery_projects",
        "merge_effect_subjects",
        "merge_effect_attempts",
    ):
        assert f"CREATE TABLE {table}" in migration
    assert "merge_recovery_writer_guard" in migration
    assert "merge_effect_subject_no_removal" in migration
    assert "merge_effect_attempt_no_removal" in migration
    assert "GRANT SELECT, INSERT, UPDATE ON merge_effect_attempts" in migration
    assert "GRANT DELETE" not in migration
    assert "INSERT INTO schema_migrations(version) VALUES (8)" in migration


def test_merge_recovery_downgrade_refuses_activation_or_history() -> None:
    migration = (ROOT / "migrations/0008_merge_effect_attempts.down.sql").read_text()
    assert "merge recovery activation/history prevents downgrade" in migration
    assert "LOCK TABLE merge_recovery_projects,merge_effect_subjects,merge_effect_attempts" in (
        migration
    )
    assert "ALTER TABLE coordination_snapshots DROP COLUMN merge_recovery_writer" in migration
    assert "DELETE FROM schema_migrations WHERE version=8" in migration


def test_dispatcher_exposes_authority_failures_on_reserved_attempt() -> None:
    subject = config().subject(
        {
            "authorization": {
                "head_sha": "a" * 40,
                "target_sha": "b" * 40,
                "prospective_merge_sha": "c" * 40,
                "prospective_tree_sha": "d" * 40,
                "pull_request_number": 7,
                "pull_request_node_id": "PR_test",
            },
            "submission": {"repository_id": PROJECT, "target_branch": "main"},
        }
    )
    attempt = SimpleNamespace(
        authorization_id="merge-authorization-1",
        subject=subject,
        fence="1" * 32,
        status="armed",
        may_execute=False,
    )
    failures = []
    registry = SimpleNamespace(
        due=lambda: attempt.authorization_id,
        existing=lambda _authorization_id: attempt,
        fail=lambda value, code: failures.append((value, code)),
    )
    dispatcher = MergeRecoveryDispatcher(registry, object(), object(), lambda: {})
    dispatcher.authorize = lambda _authorization_id: (_ for _ in ()).throw(
        MergeRecoveryError("merge_recovery_policy_unavailable")
    )

    assert dispatcher.once()
    assert failures == [(attempt, "merge_recovery_policy_unavailable")]
