"""Exercise watcher proofs across the real production reconstruction boundary."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from agentic_task import coordination, governance_backend, pilot_service as pilot
from tests.test_governance_backend import Fixture, PROJECT


class SnapshotStore:
    """Copy snapshots like a database transaction; never share backend objects."""

    def __init__(self) -> None:
        self.snapshot = None
        self.fail_commit = False

    def latest_snapshot(self, project_id: str) -> Any:
        assert project_id == PROJECT
        return copy.deepcopy(self.snapshot)

    def mutate_snapshot(self, project_id: str, mutation: Any, *, project_result: Any = None) -> Any:
        assert project_id == PROJECT
        snapshot, result = mutation(copy.deepcopy(self.snapshot))
        class Cursor:
            def execute(self, query: str, params: Any = ()) -> None:
                assert any(table in query for table in ("FROM publication_projects", "FROM publication_jobs", "FROM publication_exclusions"))

            def fetchone(self) -> None:
                return None

            def fetchall(self) -> list[Any]:
                return []

        if project_result is not None:
            project_result(Cursor(), snapshot, result)
        if self.fail_commit:
            raise RuntimeError("injected transaction rollback")
        self.snapshot = copy.deepcopy(snapshot)
        return result


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Any:
    source = Fixture()
    monkeypatch.setattr(coordination, "_utc_now", source.clock)
    monkeypatch.setattr(governance_backend, "_utc_now", source.clock)
    state = source.backend.export_state()["coordination"]
    catalog = pilot.PilotCatalog(
        raw_hash="watcher-test-catalog",
        clones=tuple(
            {key: clone[key] for key in ("clone_id", "worktree_id", "device_id", "canonical_remote")}
            for clone in state["clones"].values()
        ),
        coordination_identities=tuple(
            {key: value for key, value in principal.items() if key != "registered_at"}
            for principal in state["identities"].values()
        ),
        human_principals={name: value["human_principal_id"] for name, value in state["identities"].items()},
        principals=source.backend._principal_catalog,
        workers=(),
        allowed_model_families=frozenset(),
    )

    def factory() -> pilot.GovernanceBackendFactory:
        return pilot.GovernanceBackendFactory(
            catalog,
            b"watcher-test-selection-secret-32-bytes",
            active_binding_signing_key=source.active_binding_key,
            canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
        )

    current_factory = factory()
    store = SnapshotStore()
    backend = pilot.PostgresSnapshotBackend(store, PROJECT, current_factory)
    for name in ("proposer", "correct"):
        identity = source.identities[name]
        session = state["sessions"][identity.session_id]
        response = backend.start_session({
            "request_id": f"start-{name}",
            **{key: session[key] for key in (
                "session_id", "project_id", "agent_principal_id", "credential_id",
                "clone_id", "worktree_id", "roles", "runtime", "model",
            )},
        })
        assert response["ok"], response
    return source, backend, store, current_factory, factory


def poll(source: Fixture, backend: Any, name: str, **extra: Any) -> Any:
    return backend.read_deliveries({
        **source.actor(name),
        "request_id": f"poll-{name}",
        **extra,
    })


def live(backend: Any) -> list[str]:
    return backend.capabilities()["features"]["live_runtime_watchers"]


def test_watcher_proof_survives_transactions_but_not_service_restart(service: Any) -> None:
    source, backend, store, factory, new_factory = service
    assert poll(source, backend, "proposer")["ok"]
    assert live(backend) == ["codex"]
    assert poll(source, backend, "correct")["ok"]
    assert live(backend) == ["claude", "codex"]
    # Another adapter for the same running service reconstructs the same proofs.
    assert live(pilot.PostgresSnapshotBackend(store, PROJECT, factory)) == ["claude", "codex"]
    # Restart constructs a new factory. Persisted receipts cannot prove it live.
    restarted = pilot.PostgresSnapshotBackend(store, PROJECT, new_factory())
    assert live(restarted) == []
    assert poll(source, restarted, "proposer")["ok"]
    assert live(restarted) == ["codex"]


def test_failed_poll_or_rolled_back_transaction_cannot_establish_proof(service: Any) -> None:
    source, backend, store, _, _ = service
    assert not poll(source, backend, "proposer", limit=0)["ok"]
    assert live(backend) == []
    store.fail_commit = True
    with pytest.raises(RuntimeError, match="transaction rollback"):
        poll(source, backend, "proposer")
    store.fail_commit = False
    assert live(backend) == []


def test_restored_proof_does_not_extend_its_lease(service: Any) -> None:
    source, backend, _, _, _ = service
    assert poll(source, backend, "proposer")["ok"]
    for index, seconds in enumerate((299, 299, 299, 2)):
        source.clock.advance(seconds)
        identity = source.identities["proposer"]
        assert backend.heartbeat({
            "request_id": f"heartbeat-{index}", "project_id": PROJECT,
            "session_id": identity.session_id, "credential_id": identity.credential_id,
        })["ok"]
    assert live(backend) == ["codex"]
    source.clock.advance(2)
    assert live(backend) == []


def test_backward_clock_cannot_make_a_future_proof_live(service: Any) -> None:
    source, backend, _, _, _ = service
    assert poll(source, backend, "proposer")["ok"]
    source.clock.advance(-1)
    assert live(backend) == []


@pytest.mark.parametrize("timestamp", ["0001-01-01T00:00:00+01:00", "2026-09-10T12:00:00"])
def test_malformed_persisted_poll_fails_with_invalid_state(service: Any, timestamp: str) -> None:
    source, backend, store, _, _ = service
    assert poll(source, backend, "proposer")["ok"]
    store.snapshot["backend"]["watcher_liveness"]["polls"]["session-proposer"]["seen_at"] = timestamp
    with pytest.raises(governance_backend.ApprovalError) as error:
        live(backend)
    assert error.value.code == "invalid_state"


def test_legacy_snapshot_requires_a_fresh_proof(service: Any) -> None:
    source, backend, store, _, _ = service
    del store.snapshot["backend"]["watcher_liveness"]
    assert live(backend) == []
    assert poll(source, backend, "proposer")["ok"]
    assert live(backend) == ["codex"]
