"""Admission and verifier regressions for untrusted host observations."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from agentic_task.governance_backend import GovernanceCoordinationBackend
from agentic_task.two_host_acceptance import (
    AcceptanceError,
    record_host_provenance,
    seal_bundle,
    verify_bundle,
    write_new_json,
)
from tests.test_governance_backend import PROJECT, Fixture, assert_error
from tests.test_two_host_acceptance import valid_bundle


def observation(fixture, index=0, actor="correct"):
    return {
        **fixture.actor(actor),
        "request_id": f"capture-{actor}-{index}",
        "run_id": f"run-{index}",
        "host_id": "colleague_b-mac",
        "observation_sha256": "sha256:" + "a" * 64,
        "captured_at": fixture.clock().isoformat().replace("+00:00", "Z"),
    }


def restore(fixture):
    return GovernanceCoordinationBackend.from_state(
        fixture.backend.export_state(),
        selection_secret=b"approval-selection-secret-0000000",
        principal_catalog={item.principal_id: item for item in fixture.identities.values()},
        coordination_clock=fixture.clock,
        approval_clock=fixture.clock,
        nonce_source=fixture.nonces,
    )


def test_principal_budget_is_atomic_durable_and_does_not_charge_replays():
    fixture = Fixture()
    requests = [observation(fixture, index) for index in range(40)]
    with ThreadPoolExecutor(max_workers=8) as executor:
        responses = list(executor.map(fixture.backend.record_host_evidence, requests))
    successful = [i for i, response in enumerate(responses) if response["ok"]]
    assert len(successful) == 32
    for response in responses:
        if not response["ok"]:
            assert_error(response, "host_evidence_limit_exceeded")

    restored = restore(fixture)
    original = successful[0]
    replay = restored.record_host_evidence(
        {**requests[original], "request_id": "lost-response-after-restart"}
    )
    assert replay["ok"], replay
    assert replay["host_evidence"] == responses[original]["host_evidence"]
    conflict = restored.record_host_evidence(
        {
            **requests[original],
            "request_id": "changed-bytes",
            "observation_sha256": "sha256:" + "b" * 64,
        }
    )
    assert_error(conflict, "host_evidence_conflict")
    assert_error(
        restored.record_host_evidence(observation(fixture, 100)),
        "host_evidence_limit_exceeded",
    )
    own_budget = restored.record_host_evidence(observation(fixture, original, "security"))
    assert own_budget["ok"], own_budget
    events = restored.audit_query(
        {**fixture.actor("correct"), "project_id": PROJECT, "limit": 999}
    )["events"]
    assert sum(event["event_type"] == "host_evidence.recorded" for event in events) == 33


def test_session_replacement_cannot_reset_principal_budget():
    fixture = Fixture()
    for index in range(32):
        assert fixture.backend.record_host_evidence(observation(fixture, index))["ok"]
    identity = fixture.identities["correct"]
    assert fixture.backend.stop_session(
        {
            "request_id": "stop-capture-session",
            "session_id": identity.session_id,
            "credential_id": identity.credential_id,
        }
    )["ok"]
    replacement = identity.session_id + "-recovered"
    assert fixture.backend.start_session(
        {
            "request_id": "recover-capture-session",
            "session_id": replacement,
            "project_id": PROJECT,
            "agent_principal_id": identity.principal_id,
            "credential_id": identity.credential_id,
            "clone_id": "clone-correct",
            "worktree_id": "main",
            "roles": ["correctness"],
            "runtime": identity.runtime,
            "model": identity.model,
        }
    )["ok"]
    request = {**observation(fixture, 100), **fixture.actor("correct", session_id=replacement)}
    restored = restore(fixture)
    assert_error(restored.record_host_evidence(request), "host_evidence_limit_exceeded")


@pytest.mark.parametrize("foreign_first", [True, False])
def test_foreign_principal_cannot_squat_on_a_host_observation(foreign_first):
    fixture = Fixture()
    order = ("security", "correct") if foreign_first else ("correct", "security")
    receipts = []
    for actor in order:
        result = fixture.backend.record_host_evidence(observation(fixture, actor=actor))
        assert result["ok"], result
        receipts.append(result["host_evidence"])
    assert receipts[0]["audit_id"] != receipts[1]["audit_id"]


@pytest.mark.parametrize("foreign_first", [True, False])
def test_foreign_record_does_not_block_or_replace_valid_physical_provenance(foreign_first):
    bundle = valid_bundle(mode="physical")
    foreign = deepcopy(bundle["service"]["events"][-1])
    foreign["audit_id"] = "foreign-host-record"
    foreign["agent_principal_id"] = "foreign-agent"
    foreign["details"]["observation_sha256"] = "sha256:" + "f" * 64
    events = bundle["service"]["events"]
    events.insert(len(events) - 1 if foreign_first else len(events), foreign)
    report = verify_bundle(seal_bundle(bundle))
    assert report.evidence_consistent, report.blockers
    assert report.blockers == ("physical_provenance_review_required",)
    assert not report.physical_acceptance


def shared_host_bundle():
    bundle = valid_bundle(mode="physical")
    host = bundle["hosts"][1]
    sibling = deepcopy(host["agents"][0])
    for key in (
        "agent_principal_id",
        "delegation_root_id",
        "initial_session_id",
        "recovery_session_id",
        "initial_credential_id",
        "recovery_credential_id",
    ):
        sibling[key] += "-sibling"
    host["agents"].append(sibling)
    bundle = seal_bundle(bundle)
    host = bundle["hosts"][1]
    for event in bundle["service"]["events"]:
        if (
            event["event_type"] == "host_evidence.recorded"
            and event["details"]["host_id"] == host["host_id"]
        ):
            event["details"]["observation_sha256"] = host["observation_sha256"]
    return seal_bundle(bundle)


def sibling_record(bundle):
    host = bundle["hosts"][1]
    sibling = host["agents"][1]
    event = deepcopy(bundle["service"]["events"][-1])
    event.update(
        audit_id="sibling-record",
        agent_principal_id=sibling["agent_principal_id"],
        session_id=sibling["recovery_session_id"],
    )
    event["details"]["delegation_root_id"] = sibling["delegation_root_id"]
    event["details"]["credential_id"] = sibling["recovery_credential_id"]
    return event


@pytest.mark.parametrize("same_digest", [True, False])
@pytest.mark.parametrize("sibling_first", [True, False])
def test_declared_sibling_cannot_block_selected_agent(same_digest, sibling_first):
    bundle = shared_host_bundle()
    assert verify_bundle(bundle).evidence_consistent
    sibling = sibling_record(bundle)
    if not same_digest:
        sibling["details"]["observation_sha256"] = "sha256:" + "f" * 64
    events = bundle["service"]["events"]
    events.insert(len(events) - 1 if sibling_first else len(events), sibling)
    report = verify_bundle(seal_bundle(bundle))
    assert report.evidence_consistent, report.blockers
    assert report.blockers == ("physical_provenance_review_required",)
    assert not report.physical_acceptance


def test_sibling_cannot_replace_selected_agents_missing_record():
    bundle = shared_host_bundle()
    bundle["service"]["events"][-1] = sibling_record(bundle)
    report = verify_bundle(seal_bundle(bundle))
    assert "host_provenance_agent_mismatch:colleague_b-mac" in report.blockers
    assert not report.evidence_consistent


def test_selected_agent_still_must_complete_rebound_work():
    bundle = shared_host_bundle()
    host = bundle["hosts"][1]
    host["provenance_agent_principal_id"] = host["agents"][1]["agent_principal_id"]
    bundle = seal_bundle(bundle)
    event = sibling_record(bundle)
    event["details"]["observation_sha256"] = bundle["hosts"][1]["observation_sha256"]
    bundle["service"]["events"][-1] = event
    report = verify_bundle(seal_bundle(bundle))
    assert "host_provenance_actor_did_not_complete_rebound_work" in report.blockers
    assert not report.physical_acceptance


def test_missing_provenance_selection_requires_recapture():
    bundle = valid_bundle(mode="physical")
    del bundle["hosts"][1]["provenance_agent_principal_id"]
    report = verify_bundle(seal_bundle(bundle))
    assert not report.schema_valid
    assert not report.physical_acceptance


@pytest.mark.parametrize("mode", ["simulation", "physical"])
@pytest.mark.parametrize("selected", ["agent:undeclared", "agent:tobias"])
def test_provenance_selection_must_belong_to_its_host(mode, selected):
    bundle = valid_bundle(mode=mode)
    bundle["hosts"][1]["provenance_agent_principal_id"] = selected
    report = verify_bundle(seal_bundle(bundle))
    assert "host_provenance_agent_selection_mismatch:colleague_b-mac" in report.blockers
    assert not report.evidence_consistent
    assert not report.physical_acceptance


def test_record_provenance_rejects_sibling_before_service_access(tmp_path):
    host = shared_host_bundle()["hosts"][1]
    path = tmp_path / "observation.json"
    write_new_json(path, host)

    def unexpected_backend(*args, **kwargs):
        pytest.fail("principal mismatch must fail before service or credential access")

    config = {
        "schema": "multi-agentic.two-host-provenance-capture",
        "schema_version": 1,
        "governance_url": "https://governance.example.invalid",
        "governance_token_file": str(tmp_path / "unused-token"),
        "host_observation_file": str(path),
        "agent_principal_id": host["agents"][1]["agent_principal_id"],
    }
    with pytest.raises(AcceptanceError, match="differs from the captured host selection"):
        record_host_provenance(config, backend_factory=unexpected_backend)
