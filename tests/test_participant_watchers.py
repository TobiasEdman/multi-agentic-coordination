"""Two people, each with Claude and Codex, must prove their own receiver sessions."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from agentic_task import coordination, governance_backend, pilot_service as pilot
from agentic_task.delivery import DurableDeliveryOutbox
from tests.test_governance_backend import (
    FakeDeliveryGateway,
    Fixture,
    PROJECT,
    _degraded_authorize,
    assert_error,
    authorize_merge,
    reach_integration,
    record_merge,
)
from tests.test_watcher_liveness import SnapshotStore, poll


PEOPLE = {"proposer": "tobias", "correct": "tobias", "integration": "colleague_b", "correct-2": "colleague_b"}


@pytest.fixture
def participants(monkeypatch: pytest.MonkeyPatch) -> Any:
    source = Fixture()
    monkeypatch.setattr(coordination, "_utc_now", source.clock)
    monkeypatch.setattr(governance_backend, "_utc_now", source.clock)
    state = source.backend.export_state()["coordination"]
    principals = {}
    identities = []
    clones = []
    for name, person in PEOPLE.items():
        identity = source.identities[name]
        device_id = f"device-{person}"
        principals[identity.principal_id] = replace(
            source.backend._principal_catalog[identity.principal_id],
            device_id=device_id,
        )
        identities.append(
            {
                **{
                    key: value
                    for key, value in state["identities"][identity.principal_id].items()
                    if key != "registered_at"
                },
                "human_principal_id": person,
                "device_id": device_id,
            }
        )
        clones.append(
            {
                "clone_id": f"clone-{name}",
                "worktree_id": "main",
                "device_id": device_id,
                "canonical_remote": pilot.BOOTSTRAP_CANONICAL_REMOTE,
            }
        )
    catalog = pilot.PilotCatalog(
        raw_hash="two-people-test",
        clones=tuple(clones),
        coordination_identities=tuple(identities),
        human_principals={f"agent-{name}": person for name, person in PEOPLE.items()},
        principals=principals,
        workers=(),
        allowed_model_families=frozenset(),
    )

    def new_factory(**options: Any) -> pilot.GovernanceBackendFactory:
        return pilot.GovernanceBackendFactory(
            catalog,
            b"participant-test-selection-secret-32-bytes",
            active_binding_signing_key=source.active_binding_key,
            canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
            **options,
        )

    old_actor = source.actor

    def actor(name: str, **options: Any) -> Any:
        request = old_actor(name, **options)
        request["human_principal_id"] = PEOPLE[name]
        request["_authenticated_actor"]["human_principal_id"] = PEOPLE[name]
        return request

    monkeypatch.setattr(source, "actor", actor)
    factory = new_factory()
    store = SnapshotStore()
    backend = pilot.PostgresSnapshotBackend(store, PROJECT, factory)
    for name in PEOPLE:
        session = state["sessions"][f"session-{name}"]
        result = backend.start_session(
            {
                "request_id": f"start-{name}",
                **{
                    key: session[key]
                    for key in (
                        "session_id",
                        "project_id",
                        "agent_principal_id",
                        "credential_id",
                        "clone_id",
                        "worktree_id",
                        "roles",
                        "runtime",
                        "model",
                    )
                },
            }
        )
        assert result["ok"], result
    return source, backend, store, factory, new_factory


def sessions(backend: Any) -> set[str]:
    return {
        item["session_id"] for item in backend.capabilities()["features"]["live_watcher_sessions"]
    }


def ready(store: Any, factory: Any, source: Fixture, *, project_id: str = PROJECT) -> None:
    backend = factory.restore(store.latest_snapshot(PROJECT)["backend"])
    # Only isolate the liveness gate; these are not production gateway evidence.
    backend._merge_gateway = source.gateway
    backend._delivery_outbox = DurableDeliveryOutbox(
        signing_key=source.active_binding_key,
        gateway=FakeDeliveryGateway(),
    )
    backend._require_deployed_autonomous_stack(source.clock(), project_id=project_id)


def test_both_runtimes_from_one_person_cannot_replace_the_other(participants: Any) -> None:
    source, backend, store, factory, _ = participants
    for name in ("proposer", "correct"):
        assert poll(source, backend, name)["ok"]
    assert backend.capabilities()["features"]["live_runtime_watchers"] == ["claude", "codex"]
    with pytest.raises(governance_backend.ApprovalError, match="agent-correct-2"):
        ready(store, factory, source)
    assert poll(source, backend, "integration")["ok"]
    with pytest.raises(governance_backend.ApprovalError, match="agent-correct-2"):
        ready(store, factory, source)
    assert poll(source, backend, "correct-2")["ok"]
    ready(store, factory, source)
    with pytest.raises(governance_backend.ApprovalError, match="live watcher"):
        ready(store, factory, source, project_id="another-project")


def test_stopped_session_cannot_lend_its_poll_to_its_replacement(participants: Any) -> None:
    source, backend, store, factory, new_factory = participants
    for name in PEOPLE:
        assert poll(source, backend, name)["ok"]
    assert backend.stop_session(
        {
            "request_id": "stop-correct",
            "project_id": PROJECT,
            "session_id": "session-correct",
            "credential_id": "credential-correct",
        }
    )["ok"]
    assert "session-correct" not in sessions(backend)
    previous = store.snapshot["backend"]["coordination"]["sessions"]["session-correct"]
    assert backend.start_session(
        {
            "request_id": "replacement-correct",
            "session_id": "replacement-correct",
            **{
                key: previous[key]
                for key in (
                    "project_id",
                    "agent_principal_id",
                    "credential_id",
                    "clone_id",
                    "worktree_id",
                    "roles",
                    "runtime",
                    "model",
                )
            },
        }
    )["ok"]
    with pytest.raises(governance_backend.ApprovalError, match="agent-correct"):
        ready(store, factory, source)
    request = source.actor("correct", session_id="replacement-correct")
    assert backend.read_deliveries({**request, "request_id": "replacement-poll"})["ok"]
    ready(store, factory, source)
    assert sessions(backend) == {
        "session-proposer",
        "replacement-correct",
        "session-correct-2",
        "session-integration",
    }
    restarted = pilot.PostgresSnapshotBackend(store, PROJECT, new_factory())
    assert sessions(restarted) == set()


def test_expired_session_or_revoked_credential_invalidates_fresh_poll(participants: Any) -> None:
    source, backend, store, factory, _ = participants
    assert poll(source, backend, "correct")["ok"]
    # Administrative revocation is not exposed as an agent protocol operation.
    restored = factory.restore(store.snapshot["backend"])
    assert restored._coordination.revoke_credential(
        {
            "request_id": "revoke-correct",
            "credential_id": "credential-correct",
        }
    )["ok"]
    store.snapshot["backend"] = restored.export_state()
    assert sessions(backend) == set()
    assert poll(source, backend, "proposer")["ok"]
    source.clock.advance(300)
    assert sessions(backend) == set()  # Session TTL, despite the 900-second watcher lease.


def test_bearer_expiry_caps_a_receiver_proof(participants: Any) -> None:
    source, backend, _, _, _ = participants
    request = source.actor("correct")
    request["_authenticated_actor"]["credential_expires_at"] = int(source.clock().timestamp()) + 30
    assert backend.read_deliveries({**request, "request_id": "expiring-bearer-poll"})["ok"]
    assert sessions(backend) == {"session-correct"}
    source.clock.advance(30)
    assert sessions(backend) == set()


def test_runtime_only_snapshot_cannot_mint_participant_proofs(participants: Any) -> None:
    _, backend, store, factory, _ = participants
    store.snapshot["backend"]["watcher_liveness"] = {
        "boot_id": factory._watcher_boot_id,
        "polls": {"claude": "2026-09-10T12:00:00Z"},
    }
    assert sessions(backend) == set()


def test_external_credential_revocation_is_rechecked_without_another_poll(
    participants: Any,
) -> None:
    source, backend, _, factory, _ = participants
    revoked = set()
    factory.watcher_credential_revoked = lambda credential_id: credential_id in revoked
    assert poll(source, backend, "correct")["ok"]
    assert sessions(backend) == {"session-correct"}
    revoked.add("credential-correct")
    assert sessions(backend) == set()

    def unavailable(credential_id: str) -> bool:
        raise RuntimeError("credential authority unavailable")

    factory.watcher_credential_revoked = unavailable
    assert sessions(backend) == set()


@pytest.mark.parametrize("required", [(), ("unknown",), ("agent-correct", "agent-correct")])
def test_required_participants_cannot_be_empty_unknown_or_duplicated(
    participants: Any,
    required: tuple[str, ...],
) -> None:
    _, _, _, _, new_factory = participants
    with pytest.raises(ValueError, match="watcher principals"):
        new_factory(autonomous_watcher_principals=required).create()


def test_required_participant_configuration_is_not_read_from_snapshot(participants: Any) -> None:
    source, backend, store, factory, _ = participants
    assert poll(source, backend, "proposer")["ok"]
    store.snapshot["backend"]["autonomous_watcher_principals"] = ["agent-proposer"]
    assert set(
        factory.restore(store.snapshot["backend"]).capabilities()["features"][
            "autonomous_watcher_principals"
        ]
    ) == {f"agent-{name}" for name in PEOPLE}


def test_merge_authorization_and_execution_both_require_each_participant() -> None:
    source = Fixture(watcher_principals=tuple(f"agent-{name}" for name in PEOPLE))
    submission_id, _, integration = reach_integration(source)
    assert_error(
        _degraded_authorize(source, source.backend, submission_id, integration, "missing-person"),
        "autonomous_stack_unavailable",
    )
    assert not source.gateway.merges
    for name in ("integration", "correct-2"):
        assert poll(source, source.backend, name)["ok"]
    authorized = authorize_merge(source, submission_id, integration)
    assert authorized["ok"]
    assert source.backend.stop_session(
        {
            "request_id": "stop-before-merge",
            "project_id": PROJECT,
            "session_id": "session-correct-2",
            "credential_id": "credential-correct-2",
        }
    )["ok"]
    assert_error(
        record_merge(source, submission_id, integration, authorized, request_id="missing-receiver"),
        "autonomous_stack_unavailable",
    )
    assert not source.gateway.merges
