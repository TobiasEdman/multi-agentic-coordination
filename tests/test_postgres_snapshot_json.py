from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
import uuid

import pytest

from agentic_task.postgres import PostgresStore
from agentic_task.pilot_provisioning import _coordination_sessions


DSN = os.environ.get("AGENTIC_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_POSTGRES_DSN not configured")
ROOT = Path(__file__).parents[1]
PROJECT = "example-consumer-pilot"


@pytest.fixture
def store() -> Any:
    import psycopg
    from psycopg import sql

    assert DSN is not None
    database = "agentic_snapshot_" + uuid.uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    try:
        yield PostgresStore(urlsplit(DSN)._replace(path="/" + database).geturl())
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


def test_snapshot_migration_preserves_records_and_round_trips_nul(
    store: PostgresStore, tmp_path: Path,
) -> None:
    import psycopg

    # Model an already-deployed version-3 database, including an immutable row.
    for path in (ROOT / "migrations").glob("*.sql"):
        if int(path.name[:4]) <= 3:
            (tmp_path / path.name).write_text(path.read_text())
    assert store.apply_migrations(tmp_path) == [1, 2, 3]
    with store.transaction() as cursor:
        cursor.execute("INSERT INTO organizations(id, name) VALUES ('snapshot-test', 'Snapshot test')")
        cursor.execute(
            "INSERT INTO repositories(project_id, organization_id, canonical_remote, "
            "service_identity, target_branch, enabled) VALUES (%s,%s,%s,%s,%s,true)",
            (PROJECT, "snapshot-test", "https://github.com/example/snapshot-test",
             "github-app:snapshot-test", "main"),
        )
    before = {"literal\\u0000key": "unchanged", "counter": 1}
    store.mutate_snapshot(PROJECT, lambda _: (before, None))
    with store.transaction() as cursor:
        cursor.execute("SELECT state, state_hash, sequence, created_at FROM coordination_snapshots")
        original = cursor.fetchone()

    assert store.apply_migrations(ROOT / "migrations") == [4, 5, 6, 7, 8]
    assert store.apply_migrations(ROOT / "migrations") == []
    with store.transaction() as cursor:
        cursor.execute("SELECT state, state_hash, sequence, created_at FROM coordination_snapshots")
        assert cursor.fetchone() == original
        cursor.execute("SELECT pg_typeof(state)::text FROM coordination_snapshots")
        assert cursor.fetchone() == ("json",)
        cursor.execute(
            "SELECT has_table_privilege('agentic_runtime','coordination_snapshots','SELECT'),"
            "has_table_privilege('agentic_runtime','coordination_snapshots','INSERT'),"
            "has_table_privilege('agentic_runtime','coordination_snapshots','UPDATE'),"
            "has_table_privilege('agentic_runtime','coordination_snapshots','DELETE')"
        )
        assert cursor.fetchone() == (True, True, False, False)

    down = (ROOT / "migrations/0004_snapshot_json.down.sql").read_text()
    with store.transaction() as cursor:
        cursor.execute(down)
    assert store.latest_snapshot(PROJECT) == before
    assert store.apply_migrations(ROOT / "migrations") == [4]

    state = {
        "project\0clone\0worktree": {"value": "left\0right"},
        "project\\u0000clone\\u0000worktree": {"value": "left\\u0000right"},
        "backend": {"coordination": {"sessions": {"session-1": {"status": "active"}}}},
    }
    assert store.mutate_snapshot(PROJECT, lambda _: (state, "written")) == "written"
    assert store.latest_snapshot(PROJECT) == state
    assert store.mutate_snapshot(PROJECT, lambda previous: (previous, "replayed")) == "replayed"
    with store.transaction() as cursor:
        cursor.execute("SELECT count(*) FROM coordination_snapshots")
        assert cursor.fetchone() == (2,)
        # Direct SQL consumers still get the same complete Python object.
        cursor.execute("SELECT state FROM coordination_snapshots ORDER BY sequence DESC LIMIT 1")
        assert cursor.fetchone()[0] == state
        assert _coordination_sessions(cursor) == state["backend"]["coordination"]["sessions"]

    for query in (
        "UPDATE coordination_snapshots SET state_hash='tampered'",
        "DELETE FROM coordination_snapshots",
    ):
        with pytest.raises(psycopg.errors.RaiseException), store.transaction() as cursor:
            cursor.execute(query)

    # This downgrade is impossible without data loss, so preserve both data
    # and migration state instead of making a lossy conversion.
    with pytest.raises(psycopg.errors.UntranslatableCharacter), store.transaction() as cursor:
        cursor.execute(down)
    assert store.latest_snapshot(PROJECT) == state
    with store.transaction() as cursor:
        cursor.execute("SELECT version FROM schema_migrations WHERE version=4")
        assert cursor.fetchone() == (4,)
        cursor.execute("SELECT pg_typeof(state)::text FROM coordination_snapshots LIMIT 1")
        assert cursor.fetchone() == ("json",)
