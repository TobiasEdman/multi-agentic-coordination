"""Exercise dispatch and interrupted merge execution against real governance.

Only Git-host effects and model execution are simulated; assignment, identity,
credential, policy, attestation and persistence transitions use production code.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from agentic_task.approval import SubmissionState
from agentic_task.governance_backend import GovernanceCoordinationBackend
from agentic_task.worker import WorkerController, WorkerError
from tests.test_governance_backend import (
    PROJECT,
    SHA,
    FakeDeliveryGateway,
    Fixture,
    assert_error,
    authorize_merge,
    reach_integration,
    reach_monitor,
    record_merge,
    worker_verification_evidence,
)
from tests.test_worker import Adapter, PollingBackend, ScopedBackend, _controller, _work


class ResumeFixture(Fixture):
    def accept_request(self, assignment, request_id):
        name = assignment["identity"]["principal_id"].removeprefix("agent-")
        return {
            **self.actor(name),
            "submission_id": assignment["submission_id"],
            "assignment_id": assignment["assignment_id"],
            "request_id": request_id,
            "resume_merge": True,
        }

    def accept(self, assignment, *, request_id):
        result = self.backend.assignment_accept(self.accept_request(assignment, request_id))
        assert result["ok"], result
        return dict(result["assignment"])


def poll(f, assignment, **extra):
    name = assignment["identity"]["principal_id"].removeprefix("agent-")
    return f.backend.assignment_next(
        {
            **f.actor(name),
            "role": assignment["role"],
            "include_accepted": True,
            "resume_merge": True,
            **extra,
        }
    )


def restore(f):
    # A JSON round trip reproduces the persisted snapshot boundary, including
    # loss of all volatile assignment tokens and watcher process leases.
    state = json.loads(json.dumps(f.backend.export_state()))
    f.backend = GovernanceCoordinationBackend.from_state(
        state,
        selection_secret=b"approval-selection-secret-0000000",
        principal_catalog={v.principal_id: v for v in f.identities.values()},
        coordination_clock=f.clock,
        approval_clock=f.clock,
        nonce_source=f.nonces,
        assignment_credential_issuer=f.issuer,
        submission_verification_gateway=f.submission_verifier,
        merge_gateway=f.gateway,
        monitor_signal_gateway=f.gateway,
        worker_attestation_verifier=f.worker_attestor,
        active_binding_signing_key=f.active_binding_key,
        delivery_gateway=FakeDeliveryGateway(),
        autonomous_watcher_principals=("agent-proposer", "agent-correct"),
        watcher_lease_seconds=24 * 60 * 60,
    )
    f.clock.advance(1)
    f.prove_runtime_watchers()


def restart_session(f, assignment, *, stop=True):
    name = assignment["identity"]["principal_id"].removeprefix("agent-")
    identity = f.identities[name]
    if stop:
        assert f.backend.stop_session(
            {
                "request_id": f"stop:{identity.session_id}",
                "session_id": identity.session_id,
                "credential_id": identity.credential_id,
            }
        )["ok"]
    new = identity.session_id + ":restart"
    assert f.backend.start_session(
        {
            "request_id": f"start:{new}",
            "session_id": new,
            "project_id": PROJECT,
            "agent_principal_id": identity.principal_id,
            "credential_id": identity.credential_id,
            "clone_id": f"clone-{name}",
            "worktree_id": "main",
            "roles": [assignment["role"]],
            "runtime": identity.runtime,
            "model": identity.model,
        }
    )["ok"]
    f.identities[name] = replace(identity, session_id=new)
    f.clock.advance(1)
    f.prove_runtime_watchers()
    return name


class BoundBackend:
    """Test service boundary: inject authenticated fixture claims, not work."""

    def __init__(self, f, name, assignment=None):
        self.f, self.name, self.assignment = f, name, assignment
        self.calls = []

    def __getattr__(self, operation):
        def invoke(request):
            self.calls.append(operation)
            claims = self.f.actor(self.name, scoped_assignment=self.assignment)
            return getattr(self.f.backend, operation)({**claims, **request})

        return invoke


def forbidden(*args, **kwargs):
    raise AssertionError("sealed integration execution must not run again")


def resumed_worker(f, assignment):
    name = assignment["identity"]["principal_id"].removeprefix("agent-")
    polling = BoundBackend(f, name)
    scoped_calls = []

    def factory(token):
        digest = hashlib.sha256(token.encode()).hexdigest()
        records = f.backend.export_state()["assignment_credentials"]
        credential = next(key for key, value in records.items() if value["token_hash"] == digest)
        bound = next(
            v
            for v in f.backend.export_state()["accepted_assignments"].values()
            if v["credential_id"] == credential
        )
        current = copy.deepcopy(assignment)
        current["identity"]["session_id"] = bound["session_id"]
        current["identity"]["credential_id"] = credential
        scoped = BoundBackend(f, name, current)
        scoped_calls.append(scoped)
        return scoped

    adapter = Adapter(None)
    adapter.evaluate = forbidden
    worker = WorkerController(
        polling,
        factory,
        adapter,
        session_id=f.identities[name].session_id,
        agent_principal_id=f.identities[name].principal_id,
        role=assignment["role"],
        submission_fetcher=forbidden,
        candidate_fetcher=forbidden,
    )
    worker._run_isolated_verification = forbidden
    worker._signed_worker_verification = forbidden
    return worker, scoped_calls


def test_completed_review_does_not_starve_integration_and_history_survives():
    f = ResumeFixture()
    sid, review, integration = reach_integration(f)
    before = f.backend._approval.review_attestations(sid)
    assert review["identity"]["principal_id"] == integration["identity"]["principal_id"]
    selected = poll(f, review)
    assert selected["assignment"]["assignment_id"] == integration["assignment_id"]
    assert selected["work"] == {"operation": "evaluate"}
    replay = f.backend.assignment_accept(f.accept_request(review, "accept-review"))
    assert_error(replay, "assignment_terminal")
    assert "credential" not in replay
    restore(f)
    assert f.backend._approval.review_attestations(sid) == before
    assert poll(f, review)["assignment"]["assignment_id"] == integration["assignment_id"]
    assert_error(
        f.backend.assignment_accept(f.accept_request(review, "accept-review")),
        "assignment_terminal",
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_legacy_dispatch_and_acceptance_cannot_resume_a_sealed_integration(legacy):
    f = Fixture() if legacy else ResumeFixture()
    sid, _, integration = reach_integration(f)
    authorize_merge(f, sid, integration)
    assert_error(poll(f, integration, resume_merge=False), "assignment_not_found")
    name = integration["identity"]["principal_id"].removeprefix("agent-")
    request = {
        **f.actor(name),
        "submission_id": sid,
        "assignment_id": integration["assignment_id"],
        "request_id": "accept-integration" if legacy else "legacy-accept",
    }
    response = f.backend.assignment_accept(request)
    assert_error(response, "assignment_terminal")
    assert "credential" not in response
    assert f.gateway.merges == []


def test_cached_acceptance_returns_current_stage_without_reissuing_authority():
    f = ResumeFixture()
    sid, _, integration = reach_integration(f)
    authorized = authorize_merge(f, sid, integration)
    before = f.issued_credentials
    replay = f.backend.assignment_accept(f.accept_request(integration, "accept-integration"))
    assert replay["work"] == {
        "operation": "record_merge",
        "authorization": authorized["authorization"],
    }
    assert replay["credential_id"] == integration["identity"]["credential_id"]
    assert f.issued_credentials == before


def test_persisted_authorized_tail_recovers_token_once_and_preserves_attestation():
    f = ResumeFixture()
    sid, _, integration = reach_integration(f)
    authorized = authorize_merge(f, sid, integration)
    sealed = f.backend._approval._record(sid).integration_attestation
    restore(f)
    replay = f.backend.assignment_accept(f.accept_request(integration, "accept-integration"))
    assert replay["ok"], replay
    assert replay["work"]["authorization"] == authorized["authorization"]
    assert replay["credential_id"] != integration["identity"]["credential_id"]
    assert replay["acceptance"]["recovery_count"] == 1
    assert f.backend._approval._record(sid).integration_attestation == sealed
    assert (
        f.backend.export_state()["assignment_credentials"][
            integration["identity"]["credential_id"]
        ]["revocation_reason"]
        == "response_recovery"
    )
    restore(f)
    assert_error(
        f.backend.assignment_accept(f.accept_request(integration, "accept-integration")),
        "credential_recovery_exhausted",
    )


@pytest.mark.parametrize("lost_effect_response", [False, True])
def test_worker_rebind_resumes_canonical_merge_without_model_or_runner(lost_effect_response):
    f = ResumeFixture()
    sid, _, integration = reach_integration(f)
    authorized = authorize_merge(f, sid, integration)
    sealed = f.backend._approval._record(sid).integration_attestation
    f.gateway.lose_first_merge_response = lost_effect_response
    if lost_effect_response:
        failed = record_merge(f, sid, integration, authorized)
        assert_error(failed, "git_host_unavailable")
        assert f.gateway.remote_merge_applied
    restore(f)
    restart_session(f, integration)
    selected = poll(f, integration)
    assert selected["work"]["operation"] == "record_merge"
    assert selected["rebind_required"]
    worker, scoped = resumed_worker(f, integration)
    result = worker.run_once()
    assert result.operation == "record_merge"
    assert scoped[0].calls == ["record_merge"]
    assert len(f.gateway.candidates) == 1
    assert len(f.gateway.merges) == 1 + lost_effect_response
    assert f.gateway.merges[-1].authorization_id == authorized["authorization"]["authorization_id"]
    assert f.backend._approval._record(sid).integration_attestation == sealed
    current = f.backend._approval.assignments(sid, current_only=True)
    rebound = next(a for a in current if a.assignment_id == integration["assignment_id"])
    assert (
        rebound.expires_at.isoformat(timespec="microseconds").replace("+00:00", "Z")
        == integration["expires_at"]
    )
    assert (
        f.backend.export_state()["assignment_credentials"][
            integration["identity"]["credential_id"]
        ]["revocation_reason"]
        == "session_rebound"
    )
    assert worker.run_once().status == "idle"
    assert "assignment-token" not in repr(result)


def test_live_previous_session_prevents_merge_tail_rebind():
    f = ResumeFixture()
    sid, _, integration = reach_integration(f)
    authorize_merge(f, sid, integration)
    restart_session(f, integration, stop=False)
    assert_error(
        f.backend.assignment_accept(f.accept_request(integration, "parallel-accept")),
        "assignment_session_active",
    )
    assert f.gateway.merges == []


@pytest.mark.parametrize(
    "stale", ["authorization", "assignment", "integration", "review", "target", "consumed"]
)
def test_stale_tail_is_not_dispatched_or_reaccepted(stale):
    f = ResumeFixture()
    if stale == "review":
        f.backend._approval._attestation_ttl = timedelta(seconds=1)
    sid, _, integration = reach_integration(f)
    f.backend._approval._attestation_ttl = (
        timedelta(seconds=1) if stale == "integration" else timedelta(hours=1)
    )
    if stale == "assignment":
        f.clock.advance(601)
        integration = f.accept(integration, request_id="accept-integration")
    authorized = authorize_merge(f, sid, integration)
    if stale == "authorization":
        f.clock.advance(300)
    elif stale == "assignment":
        f.clock.advance(299)
    elif stale in {"review", "integration"}:
        f.clock.advance(1)
    elif stale == "target":
        f.backend._approval.target_moved(sid, SHA["head2"])
    else:
        assert record_merge(f, sid, integration, authorized)["ok"]
    assert_error(poll(f, integration), "assignment_not_found")
    denied = f.backend.assignment_accept(f.accept_request(integration, "accept-integration"))
    assert not denied["ok"] and "credential" not in denied
    assert len(f.gateway.merges) == int(stale == "consumed")


def test_expired_sealed_integration_is_rejected_before_git_effect():
    f = ResumeFixture()
    sid, _, integration = reach_integration(f)
    f.backend._approval._attestation_ttl = timedelta(seconds=1)
    authorized = authorize_merge(f, sid, integration)
    f.clock.advance(1)
    assert_error(record_merge(f, sid, integration, authorized), "integration_expired")
    assert f.gateway.merges == []


def test_review_expiring_during_verification_leaves_sealed_unauthorized_work_blocked():
    f = ResumeFixture()
    f.backend._approval._attestation_ttl = timedelta(seconds=1)
    sid, _, integration = reach_integration(f)
    verify = f.gateway.verify_candidate

    def slow(candidate):
        f.clock.advance(2)
        return verify(candidate)

    f.gateway.verify_candidate = slow
    name = integration["identity"]["principal_id"].removeprefix("agent-")
    request = {
        **f.actor(name, scoped_assignment=integration),
        "submission_id": sid,
        "assignment_id": integration["assignment_id"],
        "head_sha": SHA["head"],
        "target_sha": SHA["target"],
    }
    assert f.backend.authorize_merge({**request, "request_id": "slow-prepare"})["ok"]
    result = f.backend.authorize_merge(
        {
            **request,
            "request_id": "slow-authorize",
            "worker_verification": worker_verification_evidence(
                f, sid, integration["assignment_id"], actor_name=name
            ),
        }
    )
    assert_error(result, "stale_approval")
    assert f.backend._approval.state(sid) is SubmissionState.INTEGRATING
    restore(f)
    assert_error(poll(f, integration), "assignment_not_found")
    assert_error(
        f.backend.assignment_accept(f.accept_request(integration, "accept-integration")),
        "assignment_terminal",
    )
    assert f.gateway.merges == []


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"operation": "run"},
        {"operation": []},
        {"operation": {}},
        {"operation": "evaluate", "authorization": {}},
        {"operation": "record_merge"},
    ],
)
def test_worker_refuses_malformed_work_without_execution(bad):
    work = _work(role="integration", purpose="integration")
    work["work"] = bad
    polling, scoped, adapter = PollingBackend(work), ScopedBackend(), Adapter(None)
    controller = _controller(polling, scoped, adapter, role="integration")
    with pytest.raises(WorkerError) as error:
        controller.run_once()
    assert error.value.code == "invalid_assignment_work"
    assert adapter.contexts == []
    assert scoped.calls == []


@pytest.mark.parametrize("value", [1, "true", [], None])
def test_resume_capability_must_be_an_explicit_boolean(value):
    f = ResumeFixture()
    _, _, integration = reach_integration(f)
    assert_error(poll(f, integration, resume_merge=value), "invalid_request")
    request = f.accept_request(integration, "invalid-resume")
    request["resume_merge"] = value
    assert_error(f.backend.assignment_accept(request), "invalid_request")


def test_missing_acceptance_stage_does_not_fall_back_to_evaluation():
    discovered = _work(role="integration", purpose="integration")
    discovered["work"] = {"operation": "record_merge"}
    accepted = copy.deepcopy(discovered)
    accepted.pop("work")
    polling = PollingBackend(discovered)
    polling.assignment_accept = lambda request: {**accepted, "credential": "scoped-test"}
    scoped, adapter = ScopedBackend(), Adapter(None)
    worker = _controller(polling, scoped, adapter, role="integration", submission_fetcher=forbidden)
    with pytest.raises(WorkerError) as error:
        worker.run_once()
    assert error.value.code == "invalid_assignment_work"
    assert scoped.calls == [] and adapter.contexts == []


def test_upgrade_requires_new_authenticated_session_for_legacy_acceptance():
    f = Fixture()
    sid, _, integration = reach_integration(f)
    authorize_merge(f, sid, integration)
    worker, _ = resumed_worker(f, integration)
    with pytest.raises(WorkerError) as error:
        worker.run_once()
    assert error.value.code == "assignment_already_accepted"
    assert f.gateway.merges == []
    restart_session(f, integration)
    worker, scoped = resumed_worker(f, integration)
    # Production request IDs include the new session and polling credential.
    worker._request_id = lambda op, aid: f"new-session:{op}:{aid}"
    assert worker.run_once().operation == "record_merge"
    assert scoped[0].calls == ["record_merge"]


def test_rebound_scope_rejects_old_session_and_old_credential():
    f = ResumeFixture()
    sid, _, integration = reach_integration(f)
    authorized = authorize_merge(f, sid, integration)
    restart_session(f, integration)
    rebound = f.backend.assignment_accept(f.accept_request(integration, "new-accept"))
    assert rebound["ok"], rebound
    denied = record_merge(f, sid, integration, authorized)
    assert_error(denied, "session_inactive")
    forged = copy.deepcopy(integration)
    forged["identity"]["session_id"] = rebound["assignment"]["identity"]["session_id"]
    assert_error(
        record_merge(f, sid, forged, authorized, request_id="old-token"), "credential_revoked"
    )
    assert f.gateway.merges == []


def test_cached_acceptance_rechecks_current_service_policy():
    f = ResumeFixture()
    sid, _, integration = reach_integration(f)
    authorize_merge(f, sid, integration)
    request = f.accept_request(integration, "accept-integration")
    # The authenticated request is unchanged; the service-side current policy
    # validator observes a revocation after the original acceptance.
    from agentic_task.approval import ApprovalError

    def revoked(*args):
        raise ApprovalError("repository_access_denied", "policy revoked")

    f.backend._validate_policy_for_submission = revoked
    assert_error(f.backend.assignment_accept(request), "repository_access_denied")
    assert f.gateway.merges == []


@pytest.mark.parametrize("signal", ["healthy", "required_ci_failure"])
def test_terminal_monitor_does_not_reappear_after_completion_or_escalation(signal):
    f = ResumeFixture()
    sid, _, monitor = reach_monitor(f)
    response = f.backend.authorize_revert(
        {
            **f.actor("monitor", scoped_assignment=monitor),
            "request_id": "monitor-result",
            "submission_id": sid,
            "assignment_id": monitor["assignment_id"],
            "signal": signal,
        }
    )
    assert response["ok"], response
    restore(f)
    assert_error(poll(f, monitor), "assignment_not_found")
    denied = f.backend.assignment_accept(f.accept_request(monitor, "accept-monitor"))
    assert not denied["ok"] and "credential" not in denied


@pytest.mark.parametrize(
    "binding",
    ["integration_assignment_id", "submission_id", "head_sha", "target_sha", "authorization_id"],
)
def test_worker_rejects_mismatched_resume_binding(binding):
    work = _work(role="integration", purpose="integration")
    authorization = {
        "authorization_id": "merge-authorization-1",
        "integration_assignment_id": "assignment-1",
        "submission_id": "submission-1",
        "head_sha": "b" * 40,
        "target_sha": "a" * 40,
    }
    authorization[binding] = "" if binding == "authorization_id" else "wrong-subject"
    work["work"] = {"operation": "record_merge", "authorization": authorization}
    scoped, adapter = ScopedBackend(), Adapter(None)
    worker = _controller(
        PollingBackend(work), scoped, adapter, role="integration", submission_fetcher=forbidden
    )
    with pytest.raises(WorkerError) as error:
        worker.run_once()
    assert error.value.code == "invalid_assignment_work"
    assert scoped.calls == [] and adapter.contexts == []
