"""Service assignment stages survive transport retries and process restarts."""

from __future__ import annotations

import copy
import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentic_task.assignment_delivery import (
    AssignmentDeliveryError,
    AssignmentObligations,
    delivery_payload,
    obligation_id,
)
from agentic_task.approval import ApprovalError
from agentic_task.pilot_service import assignment_credential_issuer
from agentic_task.pilot_worker import _binding_request_id_factory
from agentic_task.worker import WorkerError, IntegrationDecision
from tests.test_assignment_resume import ResumeFixture, poll, restore, resumed_worker
from tests.test_governance_backend import (
    PROJECT,
    SHA,
    assert_error,
    authorize_merge,
    reach_integration,
    worker_verification_evidence,
)


def review_fixture():
    f = ResumeFixture()
    f.enable_goal()
    _, submitted = f.submit()
    assert submitted["ok"], submitted
    return f, submitted["assignments"][0]


def actor(f, assignment):
    return f.actor(assignment["identity"]["principal_id"].removeprefix("agent-"))


def deliveries(f, assignment, **extra):
    response = f.backend.read_deliveries(
        {
            **actor(f, assignment),
            "request_id": "poll-" + uuid4().hex,
            "assignment_delivery": True,
            **extra,
        }
    )
    assert response["ok"], response
    return response["deliveries"]


def selector(delivery):
    return {"delivery_id": delivery["delivery_id"], "delivery_signature": delivery["signature"]}


def accept(f, assignment, delivery, **extra):
    return f.backend.assignment_accept(
        {
            **f.accept_request(assignment, "accept-" + uuid4().hex),
            **selector(delivery),
            **extra,
        }
    )


def acknowledge(f, assignment, delivery):
    return f.backend.acknowledge_delivery(
        {
            **actor(f, assignment),
            "request_id": "ack-" + uuid4().hex,
            **selector(delivery),
        }
    )


def obligations(f, assignment):
    result = f.backend.approval_status(
        {
            **actor(f, assignment),
            "submission_id": assignment["submission_id"],
        }
    )
    assert result["ok"], result
    return result["assignment_obligations"]


def test_governance_transition_persists_obligation_before_any_receiver_poll():
    f, assignment = review_fixture()
    records = obligations(f, assignment)
    assert len(records) == 1
    assert records[0]["status"] == "pending"
    assert records[0]["intent"]["assignment_id"] == assignment["assignment_id"]
    assert records[0]["delivery_ids"] == []
    generic = f.backend.read_deliveries(actor(f, assignment))
    assert generic["ok"] and generic["deliveries"] == []
    restore(f)
    first = deliveries(f, assignment)
    assert len(first) == 1
    assert deliveries(f, assignment)[0]["delivery_id"] == first[0]["delivery_id"]
    assert_error(acknowledge(f, assignment, first[0]), "assignment_work_pending")
    assert accept(f, assignment, first[0])["ok"]
    assert_error(acknowledge(f, assignment, first[0]), "assignment_work_pending")


def test_selector_never_falls_back_to_another_stage_of_same_assignment():
    f = ResumeFixture()
    sid, review, integration = reach_integration(f)
    old = deliveries(f, integration)[0]
    assert poll(f, integration, **selector(old))["work"] == {"operation": "evaluate"}
    authorization = authorize_merge(f, sid, integration)
    result = poll(f, integration, **selector(old))
    assert result["ok"] and result["delivery_resolution"]["outcome"] == "no_longer_actionable"
    assert_error(accept(f, integration, old), "assignment_delivery_resolved")
    stages = obligations(f, integration)
    pending = [item for item in stages if item["status"] == "pending"]
    assert len(pending) == 1
    assert (
        pending[0]["intent"]["authorization_id"]
        == authorization["authorization"]["authorization_id"]
    )
    assert acknowledge(f, integration, old)["ok"]
    restore(f)
    new = deliveries(f, integration)[0]
    assert new["delivery_id"] != old["delivery_id"]
    assert poll(f, integration, **selector(new))["work"]["operation"] == "record_merge"


@pytest.mark.parametrize("field,value", [("delivery_id", "unknown"), ("delivery_signature", "bad")])
def test_selector_rejects_unknown_or_tampered_delivery(field, value):
    f, assignment = review_fixture()
    delivery = deliveries(f, assignment)[0]
    selected = selector(delivery)
    selected[field] = value
    result = poll(f, assignment, **selected)
    assert result["ok"] is False
    assert "assignment" not in result


def test_acceptance_cannot_substitute_a_different_assignment():
    f, assignment = review_fixture()
    delivery = deliveries(f, assignment)[0]
    result = accept(f, assignment, delivery, assignment_id="another-assignment")
    assert_error(result, "assignment_delivery_mismatch")


def test_public_namespace_and_legacy_preacked_collision_cannot_hide_pending_work():
    f, assignment = review_fixture()
    obligation = obligations(f, assignment)[0]
    payload = delivery_payload(obligation["intent"])
    claims = actor(f, assignment)
    request = {
        **claims,
        "request_id": "precreate",
        "delivery_kind": "runtime_wakeup",
        "receiver": {
            "type": "runtime",
            "runtime": assignment["identity"]["runtime"],
            "runtime_principal": assignment["identity"]["principal_id"],
            "runtime_session": assignment["identity"]["session_id"],
        },
        "payload": payload,
    }
    assert_error(f.backend.request_delivery(request), "reserved_delivery_namespace")
    # Reconstruct a record admitted by the previous version before the namespace
    # was reserved. No service obligation is attached to this generic record.
    identity = f.backend._trusted_actor(claims)
    sender = f.backend._delivery_sender(claims, identity)
    legacy = f.backend._delivery_outbox.request(
        project_id=PROJECT,
        delivery_kind="runtime_wakeup",
        receiver=request["receiver"],
        payload=payload,
        sender=sender,
        now=f.clock(),
    )
    f.backend._delivery_outbox.submit(
        delivery_id=legacy["delivery_id"],
        signature=legacy["signature"],
        actor=sender,
        now=f.clock(),
    )
    observed = f.backend._delivery_outbox.read_for_receiver(
        project_id=PROJECT,
        actor=sender,
        now=f.clock(),
    )[0][0]
    f.backend._delivery_outbox.acknowledge(
        delivery_id=observed["delivery_id"],
        signature=observed["signature"],
        actor=sender,
        now=f.clock(),
    )
    materialized = deliveries(f, assignment)
    assert len(materialized) == 1 and materialized[0]["delivery_id"] != legacy["delivery_id"]
    assert_error(acknowledge(f, assignment, materialized[0]), "assignment_work_pending")


def production_issuer(f, key=b"assignment-replay-test-signing-key-32-bytes"):
    issuer = assignment_credential_issuer(
        key,
        SimpleNamespace(
            human_principals={
                item.principal_id: "human-" + name for name, item in f.identities.items()
            }
        ),
    )
    f.issuer = issuer
    f.backend._assignment_credential_issuer = issuer


def targeted_worker(f, assignment, delivery):
    worker, scoped = resumed_worker(f, assignment)
    binding = actor(f, assignment)
    worker._request_id = _binding_request_id_factory(
        binding["session_id"],
        binding["credential_id"],
        delivery_attempt=delivery["delivery_id"] + ":" + uuid4().hex,
    )
    return worker, scoped


def test_production_token_replay_survives_many_fresh_backends_without_new_grants(monkeypatch):
    f, assignment = review_fixture()
    production_issuer(f)
    base_policy = f.policy
    monkeypatch.setattr(
        f,
        "policy",
        lambda: {
            **base_policy(),
            "verified_at": f.clock().isoformat(),
            "expires_at": (f.clock() + timedelta(seconds=300)).isoformat(),
        },
    )
    delivery = deliveries(f, assignment)[0]
    initial = accept(f, assignment, delivery)
    assert initial["ok"], initial
    authority = f.backend.export_state()["assignment_credentials"]
    binding = copy.deepcopy(initial["acceptance"])
    for _ in range(5):
        restore(f)
        result = accept(f, assignment, delivery)
        assert result["ok"], result
        assert result["credential"] == initial["credential"]
        assert result["acceptance"] == binding
        assert f.backend.export_state()["assignment_credentials"] == authority
    assert_error(acknowledge(f, assignment, delivery), "assignment_work_pending")


def test_changed_signer_never_falls_back_to_minting_a_replacement():
    f, assignment = review_fixture()
    production_issuer(f)
    delivery = deliveries(f, assignment)[0]
    assert accept(f, assignment, delivery)["ok"]
    before = f.backend.export_state()["assignment_credentials"]
    production_issuer(f, b"changed-assignment-signing-key-32-bytes")
    assert_error(accept(f, assignment, delivery), "credential_replay_failed")
    assert f.backend.export_state()["assignment_credentials"] == before


def test_targeted_worker_does_not_treat_unknown_delivery_as_idle():
    f, assignment = review_fixture()
    worker, _ = resumed_worker(f, assignment)
    with pytest.raises(WorkerError):
        worker.run_once(delivery={"delivery_id": "unknown", "signature": "bad"})


def test_completed_delivery_is_a_verified_noop_without_model_or_runner():
    f = ResumeFixture()
    sid, _, integration = reach_integration(f)
    old = deliveries(f, integration)[0]
    authorize_merge(f, sid, integration)
    worker, scoped = targeted_worker(f, integration, old)
    result = worker.run_once(delivery=old)
    assert result.status == "completed" and result.operation == "delivery_resolved"
    assert scoped == []


def test_registry_rejects_resurrection_and_malformed_snapshot():
    f, assignment = review_fixture()
    state = f.backend.export_state()["assignment_obligations"]
    registry = AssignmentObligations.from_state(json.loads(json.dumps(state)))
    intent = obligations(f, assignment)[0]["intent"]
    registry.synchronize([], f.clock().isoformat())
    with pytest.raises(AssignmentDeliveryError, match="regain authority"):
        registry.synchronize([intent], f.clock().isoformat())
    state["records"][next(iter(state["records"]))]["intent"]["goal_digest"] = "a" * 64
    with pytest.raises(AssignmentDeliveryError, match="digest differs"):
        AssignmentObligations.from_state(state)


def test_removed_reverse_link_cannot_turn_service_work_into_a_generic_ack():
    f, assignment = review_fixture()
    delivery = deliveries(f, assignment)[0]
    identifier = obligations(f, assignment)[0]["obligation_id"]
    f.backend._assignment_obligations._records[identifier]["delivery_ids"] = []
    f.backend._assignment_obligations._deliveries.clear()
    assert_error(acknowledge(f, assignment, delivery), "assignment_delivery_unknown")
    with pytest.raises(ApprovalError, match="no obligation binding"):
        restore(f)


def test_recomputed_obligation_hash_cannot_point_at_a_different_project():
    f, assignment = review_fixture()
    record = f.backend._assignment_obligations._records.pop(
        obligations(f, assignment)[0]["obligation_id"]
    )
    record["intent"]["project_id"] = "another-project"
    f.backend._assignment_obligations._records[obligation_id(record["intent"])] = record
    with pytest.raises(ApprovalError, match="submission has no authority"):
        restore(f)


def test_policy_movement_resolves_old_delivery_with_visible_permanent_block(monkeypatch):
    f, assignment = review_fixture()
    old = deliveries(f, assignment)[0]
    assert accept(f, assignment, old)["ok"]
    original_policy = f.policy
    monkeypatch.setattr(f, "policy", lambda: {**original_policy(), "policy_hash": "4" * 64})
    # A disjoint current-policy submission is selected for the same receiver.
    f.submission_verifier.goal_contract["scope"] = ["src/planner/other.py"]
    _, current = f.submit(
        request_id="new-policy",
        task_id="new-policy",
        handoff_paths=("src/planner/other.py",),
        trusted_paths=("src/planner/other.py",),
    )
    assert current["ok"], current
    assert (
        current["assignments"][0]["identity"]["principal_id"]
        == assignment["identity"]["principal_id"]
    )
    received = deliveries(f, assignment)
    assert len(received) == 2
    old_result = poll(f, assignment, **selector(old))
    assert old_result["delivery_resolution"]["reason"] == "policy_moved"
    assert acknowledge(f, assignment, old)["ok"]
    assert (
        poll(f, current["assignments"][0], **selector(received[1]))["work"]["operation"]
        == "evaluate"
    )
    # Restoring identical policy bytes does not silently reactivate old work.
    monkeypatch.setattr(f, "policy", original_policy)
    result = poll(f, assignment, **selector(old))
    assert result["delivery_resolution"]["reason"] == "policy_moved"
    assert_error(accept(f, assignment, old), "assignment_delivery_resolved")
    restore(f)
    assert poll(f, assignment, **selector(old))["delivery_resolution"]["reason"] == "policy_moved"


def test_invalid_policy_evidence_cannot_manufacture_a_policy_moved_disposition():
    f, assignment = review_fixture()
    old = deliveries(f, assignment)[0]
    before = f.backend.export_state()["assignment_obligations"]
    result = f.backend.assignment_next(
        {
            **actor(f, assignment),
            **selector(old),
            "_service_policy_evidence": {},
        }
    )
    assert result["ok"] is False
    assert f.backend.export_state()["assignment_obligations"] == before


def test_offline_receiver_policy_disposition_is_visible_without_a_delivery(monkeypatch):
    f, assignment = review_fixture()
    original_policy = f.policy
    monkeypatch.setattr(f, "policy", lambda: {**original_policy(), "policy_hash": "4" * 64})
    status = f.backend.approval_status(
        {**actor(f, assignment), "submission_id": assignment["submission_id"]}
    )
    assert status["ok"] and not status["policy_binding_current"]
    assert status["blocked_reason"] == "policy_moved"
    assert not status["quorum_satisfied"]
    record = status["assignment_obligations"][0]
    assert record["delivery_ids"] == [] and record["resolution_reason"] == "policy_moved"
    assert deliveries(f, assignment) == []
    restore(f)
    assert obligations(f, assignment)[0]["resolution_reason"] == "policy_moved"


@pytest.mark.parametrize("legacy", [False, True])
def test_policy_block_persists_without_any_current_work(monkeypatch, legacy):
    f, assignment = review_fixture()
    original_policy = f.policy
    f.clock.advance(901)
    if legacy:
        state = f.backend.export_state()
        state["state_version"] = "1"
        state.pop("assignment_obligations")
        monkeypatch.setattr(f.backend, "export_state", lambda: state)
        restore(f)
    monkeypatch.setattr(f, "policy", lambda: {**original_policy(), "policy_hash": "4" * 64})
    request = {**actor(f, assignment), "submission_id": assignment["submission_id"]}
    status = f.backend.approval_status(request)
    assert status["ok"] and status["blocked_reason"] == "policy_moved"
    assert f.backend._assignment_obligations.submission_blocked(assignment["submission_id"])
    assert len(f.backend._approval.assignments(assignment["submission_id"])) == 1
    monkeypatch.setattr(f, "policy", original_policy)
    restore(f)
    status = f.backend.approval_status(
        {**actor(f, assignment), "submission_id": assignment["submission_id"]}
    )
    assert status["ok"] and status["blocked_reason"] == "policy_moved"
    assert not status["quorum_satisfied"]
    assert len(f.backend._approval.assignments(assignment["submission_id"])) == 1
    assert deliveries(f, assignment) == []


def test_generic_poller_never_executes_an_existing_service_assignment():
    f, assignment = review_fixture()
    assert deliveries(f, assignment)
    assert f.backend.read_deliveries(actor(f, assignment))["deliveries"] == []


def test_legacy_migration_quarantines_unlinked_reserved_reference(monkeypatch):
    f, assignment = review_fixture()
    delivery = deliveries(f, assignment)[0]
    state = f.backend.export_state()
    state["state_version"] = "1"
    state.pop("assignment_obligations")
    monkeypatch.setattr(f.backend, "export_state", lambda: state)
    restore(f)
    rejected = f.backend._delivery_outbox.inspect(delivery["delivery_id"])
    assert rejected["state"] == "dead_letter"
    assert rejected["last_error"] == "unlinked_legacy_assignment_reference"
    assert_error(acknowledge(f, assignment, delivery), "assignment_delivery_unknown")
    replacement = deliveries(f, assignment)
    assert len(replacement) == 1 and replacement[0]["delivery_id"] != delivery["delivery_id"]


def test_unrelated_generic_delivery_does_not_poison_assignment_only_poll():
    f, assignment = review_fixture()
    who = actor(f, assignment)
    created = f.backend.request_delivery(
        {
            **who,
            "request_id": "generic",
            "delivery_kind": "runtime_wakeup",
            "receiver": {
                "type": "runtime",
                "runtime": assignment["identity"]["runtime"],
                "runtime_principal": assignment["identity"]["principal_id"],
                "runtime_session": assignment["identity"]["session_id"],
            },
            "payload": {
                "pointer": "agentic-artifact://generic/note",
                "artifact_id": "note",
                "artifact_sha": "1" * 64,
                "goal_digest": "2" * 64,
            },
        }
    )
    assert created["ok"], created
    assert f.backend.submit_delivery({**who, **selector(created), "request_id": "submit-generic"})[
        "ok"
    ]
    selected = deliveries(f, assignment, limit=1)
    assert len(selected) == 1 and selected[0]["delivery_id"] != created["delivery_id"]
    generic = f.backend.read_deliveries(who)
    assert generic["deliveries"][0]["delivery_id"] == created["delivery_id"]


def test_failed_authorization_leaves_visible_blocked_tail_before_ack():
    f = ResumeFixture()
    f.backend._approval._attestation_ttl = timedelta(seconds=1)
    sid, _, integration = reach_integration(f)
    delivery = deliveries(f, integration)[0]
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
    assert f.backend.authorize_merge({**request, "request_id": "prepare"})["ok"]
    denied = f.backend.authorize_merge(
        {
            **request,
            "request_id": "authorize",
            "worker_verification": worker_verification_evidence(
                f, sid, integration["assignment_id"], actor_name=name
            ),
        }
    )
    assert_error(denied, "stale_approval")
    result = poll(f, integration, **selector(delivery))
    assert result["delivery_resolution"]["reason"] == "blocked_authorization_unavailable"
    assert acknowledge(f, integration, delivery)["ok"]
    restore(f)
    # Select the delivery's own obligation: obligations created in the same
    # instant are ordered by their hash-derived id, not by creation.
    obligation = next(
        o for o in obligations(f, integration) if delivery["delivery_id"] in o["delivery_ids"]
    )
    assert obligation["resolution_reason"] == "blocked_authorization_unavailable"
    assert f.gateway.merges == []


def test_targeted_workers_evaluate_then_merge_only_from_successor_delivery(tmp_path):
    f = ResumeFixture()
    production_issuer(f)
    sid, _, integration = reach_integration(f)
    evaluate = deliveries(f, integration)[0]
    worker, scoped = targeted_worker(f, integration, evaluate)
    worker._submission_fetcher = lambda *args: None
    worker._candidate_fetcher = lambda *args: None
    worker._verification_plan = SimpleNamespace(repository=tmp_path)
    worker._run_isolated_verification = lambda *args, **kwargs: None
    calls = []
    worker._adapter.evaluate = lambda context: calls.append("model") or IntegrationDecision(True)
    worker._signed_worker_verification = lambda *args, **kwargs: worker_verification_evidence(
        f,
        sid,
        integration["assignment_id"],
        actor_name=integration["identity"]["principal_id"].removeprefix("agent-"),
    )
    result = worker.run_once(delivery=evaluate)
    assert result.status == "completed" and result.operation == "authorize_merge"
    assert f.gateway.merges == []
    assert scoped[0].calls == ["authorize_merge", "authorize_merge"]
    assert calls == ["model"]
    assert acknowledge(f, integration, evaluate)["ok"]
    restore(f)
    merge = deliveries(f, integration)[0]
    assert merge["delivery_id"] != evaluate["delivery_id"]
    resumed, scoped = targeted_worker(f, integration, merge)
    merged = resumed.run_once(delivery=merge)
    assert merged.status == "completed" and merged.operation == "record_merge"
    assert scoped[0].calls == ["record_merge"]
    assert len(f.gateway.merges) == 1
    assert acknowledge(f, integration, merge)["ok"]
    # Lost ACK response and a fresh one-shot never execute the merge twice.
    restore(f)
    again, scoped = targeted_worker(f, integration, merge)
    assert again.run_once(delivery=merge).operation == "delivery_resolved"
    assert scoped == [] and len(f.gateway.merges) == 1
    assert acknowledge(f, integration, merge)["ok"]


@pytest.mark.parametrize(
    "results",
    [
        (("required/ci", "github-app:ci", SHA["head"], "success"),),
        (("required/ci", "github-app:ci", SHA["merge"], "failure"),),
        (("other/ci", "github-app:ci", SHA["merge"], "success"),),
        (("required/ci", "github-app:ci", SHA["merge"], "success"),) * 2,
        (("required/ci",),),
    ],
)
def test_nonempty_preparation_results_cannot_supply_bad_or_partial_evidence(results):
    f = ResumeFixture()
    production_issuer(f)
    _, _, integration = reach_integration(f)
    delivery = deliveries(f, integration)[0]
    worker, _ = targeted_worker(f, integration, delivery)
    scoped_factory = worker._scoped_factory

    def changed_response(token):
        backend = scoped_factory(token)

        def prepare(request):
            response = backend.authorize_merge(request)
            assert response["ok"] and response["verification_required"]
            response["candidate"]["check_results"] = results
            return response

        return SimpleNamespace(authorize_merge=prepare)

    worker._scoped_factory = changed_response
    worker._submission_fetcher = lambda *args: None
    with pytest.raises(WorkerError):
        worker.run_once(delivery=delivery)
    assert f.gateway.merges == []
