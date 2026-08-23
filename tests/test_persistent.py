from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from agentic_task.persistent import PersistentCoordinationBackend


class CounterBackend:
    def __init__(self, count: int = 0) -> None:
        self.count = count

    def capabilities(self) -> Mapping[str, Any]:
        return {"backend": "counter", "features": {"idempotency": True}}

    def claim(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.count += 1
        return {"ok": True, "count": self.count}

    def export_state(self) -> Mapping[str, Any]:
        return {"count": self.count}


class MemorySnapshotStore:
    def __init__(self) -> None:
        self.state: dict[str, Any] | None = None
        self.transitions = 0

    def latest_snapshot(self, project_id: str) -> dict[str, Any] | None:
        return self.state

    def mutate_snapshot(
        self,
        project_id: str,
        mutation: Callable[
            [dict[str, Any] | None], tuple[Mapping[str, Any], Mapping[str, Any]]
        ],
    ) -> Mapping[str, Any]:
        state, result = mutation(self.state)
        self.state = dict(state)
        self.transitions += 1
        return result


def test_each_operation_restores_and_persists_under_store_transition() -> None:
    store = MemorySnapshotStore()
    backend = PersistentCoordinationBackend(
        store,
        project_id="example-consumer-pilot",
        create_backend=CounterBackend,
        restore_backend=lambda state: CounterBackend(int(state["count"])),
        operations={"claim"},
    )
    request = {"project_id": "example-consumer-pilot"}
    assert backend.claim(request) == {"ok": True, "count": 1}
    assert backend.claim(request) == {"ok": True, "count": 2}
    assert store.state == {"count": 2}
    assert store.transitions == 2


def test_capabilities_report_durable_postgresql_without_mutation() -> None:
    store = MemorySnapshotStore()
    backend = PersistentCoordinationBackend(
        store,
        project_id="example-consumer-pilot",
        create_backend=CounterBackend,
        restore_backend=lambda state: CounterBackend(int(state["count"])),
        operations={"claim"},
    )
    capabilities = backend.capabilities()
    assert capabilities["backend"] == "postgresql"
    assert capabilities["durable"] is True
    assert capabilities["operations"] == ["claim"]
    assert store.transitions == 0


def test_project_mismatch_never_reaches_store() -> None:
    store = MemorySnapshotStore()
    backend = PersistentCoordinationBackend(
        store,
        project_id="example-consumer-pilot",
        create_backend=CounterBackend,
        restore_backend=lambda state: CounterBackend(int(state["count"])),
        operations={"claim"},
    )
    result = backend.claim({"project_id": "other"})
    assert result["error"]["code"] == "repository_access_denied"
    assert store.transitions == 0
