"""Transactional PostgreSQL persistence adapter for a stateful backend."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Protocol

from agentic_task.backend import PROTOCOL_VERSION


class StatefulBackend(Protocol):
    def capabilities(self) -> Mapping[str, Any]: ...
    def export_state(self) -> Mapping[str, Any]: ...


class SnapshotStore(Protocol):
    def latest_snapshot(self, project_id: str) -> dict[str, Any] | None: ...
    def mutate_snapshot(
        self,
        project_id: str,
        mutation: Callable[
            [dict[str, Any] | None], tuple[Mapping[str, Any], Mapping[str, Any]]
        ],
    ) -> Mapping[str, Any]: ...


class PersistentCoordinationBackend:
    """Restore, execute and append one state transition under a DB lock."""

    def __init__(
        self,
        store: SnapshotStore,
        *,
        project_id: str,
        create_backend: Callable[[], StatefulBackend],
        restore_backend: Callable[[Mapping[str, Any]], StatefulBackend],
        operations: set[str],
    ) -> None:
        if not project_id or not operations:
            raise ValueError("project_id and operations are required")
        self._store = store
        self._project_id = project_id
        self._create_backend = create_backend
        self._restore_backend = restore_backend
        self._operations = frozenset(operations)

    def capabilities(self) -> Mapping[str, Any]:
        state = self._store.latest_snapshot(self._project_id)
        backend = self._restore_backend(state) if state is not None else self._create_backend()
        result = dict(backend.capabilities())
        result.update(
            {
                "backend": "postgresql",
                "protocol_version": PROTOCOL_VERSION,
                "operations": sorted(self._operations),
                "durable": True,
            }
        )
        return result

    def __getattr__(self, operation: str) -> Any:
        if operation not in self._operations:
            raise AttributeError(operation)

        def execute(request: Mapping[str, Any]) -> Mapping[str, Any]:
            if request.get("project_id") != self._project_id:
                return {
                    "ok": False,
                    "error": {
                        "code": "repository_access_denied",
                        "message": "request is scoped to another project",
                        "details": {},
                    },
                }

            def transition(
                state: dict[str, Any] | None,
            ) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
                backend = (
                    self._restore_backend(state) if state is not None else self._create_backend()
                )
                result = getattr(backend, operation)(request)
                if not isinstance(result, Mapping):
                    raise RuntimeError("stateful backend returned a non-object response")
                return backend.export_state(), result

            return self._store.mutate_snapshot(self._project_id, transition)

        return execute

