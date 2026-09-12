"""Run the watcher reconstruction scenario against an isolated real database."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
import uuid

import pytest

from agentic_task.pilot_service import PostgresSnapshotBackend
from agentic_task.postgres import PostgresStore
from tests.test_governance_backend import PROJECT
from tests.test_watcher_liveness import live, poll
from tests.test_participant_watchers import PEOPLE, participants as participants, ready, sessions


DSN = os.environ.get("AGENTIC_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_POSTGRES_DSN not configured")


def test_real_postgres_watcher_commit_rollback_concurrency_and_restart(participants: Any) -> None:
    import psycopg
    from psycopg import sql

    assert DSN is not None
    # The integration DSN names test infrastructure with migration privileges.
    # Isolate this scenario from the other provisioning/migration tests.
    database = "agentic_watcher_" + uuid.uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    dsn = urlsplit(DSN)._replace(path="/" + database).geturl()
    try:
        store = PostgresStore(dsn)
        assert store.apply_migrations(Path(__file__).parents[1] / "migrations") == [1, 2, 3, 4, 5, 6, 7, 8]
        with store.transaction() as cursor:
            cursor.execute(
                "INSERT INTO organizations(id, name) VALUES ('watcher-test', 'Watcher test')"
            )
            cursor.execute(
                "INSERT INTO repositories(project_id, organization_id, canonical_remote, "
                "service_identity, target_branch, enabled) VALUES (%s,%s,%s,%s,%s,true)",
                (
                    PROJECT,
                    "watcher-test",
                    "https://github.com/TobiasEdman/example-consumer",
                    "github-app:watcher-test",
                    "main",
                ),
            )
        source, _, memory_store, factory, new_factory = participants
        store.mutate_snapshot(PROJECT, lambda _: (memory_store.snapshot, None))
        backend = PostgresSnapshotBackend(store, PROJECT, factory)

        assert not poll(source, backend, "proposer", limit=0)["ok"]
        assert live(backend) == []

        def rolled_back_poll(snapshot: Any) -> Any:
            transient = factory.restore(snapshot["backend"])
            assert poll(source, transient, "proposer")["ok"]
            snapshot["backend"] = transient.export_state()
            raise RuntimeError("injected transaction rollback")

        with pytest.raises(RuntimeError, match="transaction rollback"):
            store.mutate_snapshot(PROJECT, rolled_back_poll)
        assert live(backend) == []

        # Independent database connections contend on the real project lock;
        # neither committed poll may overwrite the other.
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(poll, source, backend, name) for name in PEOPLE]
            assert all(future.result()["ok"] for future in futures)
        assert live(backend) == ["claude", "codex"]
        assert sessions(backend) == {f"session-{name}" for name in PEOPLE}
        ready(store, factory, source)
        assert live(PostgresSnapshotBackend(PostgresStore(dsn), PROJECT, factory)) == [
            "claude",
            "codex",
        ]

        # Bound heartbeats use the same snapshot reconstruction as production.
        # Keep all four participants alive beyond the 300-second session TTL.
        bindings = memory_store.snapshot["backend"]["coordination"]["sessions"]
        for _ in range(12):
            source.clock.advance(60)
            for name in PEOPLE:
                session = bindings[f"session-{name}"]
                request = {
                    **source.actor(name),
                    **{
                        key: session[key]
                        for key in ("clone_id", "worktree_id", "runtime", "model", "roles")
                    },
                    "request_id": "heartbeat-" + uuid.uuid4().hex,
                }
                assert backend.heartbeat(request)["ok"]
                assert poll(source, backend, name)["ok"]
        assert sessions(backend) == {f"session-{name}" for name in PEOPLE}
        ready(store, factory, source)
        before = store.latest_snapshot(PROJECT)["backend"]["coordination"]["sessions"]
        denied = backend.heartbeat(
            {**request, "request_id": "wrong-binding", "worktree_id": "another-worktree"}
        )
        assert denied["error"]["code"] == "session_binding_mismatch"
        assert store.latest_snapshot(PROJECT)["backend"]["coordination"]["sessions"] == before

        restarted = PostgresSnapshotBackend(PostgresStore(dsn), PROJECT, new_factory())
        assert live(restarted) == []
        assert poll(source, restarted, "proposer")["ok"]
        assert live(restarted) == ["codex"]
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
