from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from agentic_task.postgres import MigrationError, PostgresStore


class FakeCursor:
    def __init__(self, rows: list[tuple[object, ...]] | None = None) -> None:
        self.rows = rows or []
        self.executed: list[tuple[str, tuple[object, ...]]] = []

    def execute(self, query: str, params: tuple[object, ...] = ()) -> None:
        self.executed.append((query, params))

    def fetchall(self) -> list[tuple[object, ...]]:
        return self.rows

    def fetchone(self) -> tuple[object, ...] | None:
        return self.rows[0] if self.rows else None


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self) -> FakeCursor:
        return self._cursor

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


class RoutingCursor:
    """Query-aware fake modelling the authority rows mutate_snapshot reads."""

    def __init__(
        self,
        registration: tuple[object, ...] | None,
        snapshot: tuple[object, ...] | None = None,
    ) -> None:
        self.registration = registration
        self.snapshot = snapshot
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.inserted: list[tuple[object, ...]] = []
        self._pending: tuple[object, ...] | None = None

    def execute(self, query: str, params: tuple[object, ...] = ()) -> None:
        self.executed.append((query, params))
        if "FROM repositories" in query:
            self._pending = self.registration
        elif "FROM coordination_snapshots" in query:
            self._pending = self.snapshot
        else:
            if "INSERT INTO coordination_snapshots" in query:
                self.inserted.append(params)
            self._pending = None

    def fetchone(self) -> tuple[object, ...] | None:
        row, self._pending = self._pending, None
        return row


def _snapshot_store(cursor: RoutingCursor) -> tuple[PostgresStore, FakeConnection]:
    connection = FakeConnection(cursor)  # type: ignore[arg-type]
    return PostgresStore("postgresql://test", connect=lambda _: connection), connection


def test_mutate_snapshot_rejects_unregistered_repository() -> None:
    cursor = RoutingCursor(registration=None)
    store, connection = _snapshot_store(cursor)
    mutations = 0

    def mutate(old: dict[str, object] | None) -> tuple[dict[str, object], str]:
        nonlocal mutations
        mutations += 1
        return {}, "never"

    with pytest.raises(RuntimeError, match="repository_not_registered"):
        store.mutate_snapshot("ghost-project", mutate)
    assert mutations == 0
    assert cursor.inserted == []
    assert connection.rollbacks == 1


@pytest.mark.parametrize(
    "registration",
    [
        (False, None),  # registration disabled
        (True, "2026-08-23T00:00:00Z"),  # emergency stop engaged
        (False, "2026-08-23T00:00:00Z"),
    ],
)
def test_mutate_snapshot_enforces_emergency_stop_and_enablement(
    registration: tuple[object, ...],
) -> None:
    cursor = RoutingCursor(registration=registration)
    store, connection = _snapshot_store(cursor)
    mutations = 0

    def mutate(old: dict[str, object] | None) -> tuple[dict[str, object], str]:
        nonlocal mutations
        mutations += 1
        return {}, "never"

    with pytest.raises(RuntimeError, match="repository_authority_inactive"):
        store.mutate_snapshot("example-consumer-pilot", mutate)
    assert mutations == 0
    assert cursor.inserted == []
    assert connection.rollbacks == 1


def test_mutate_snapshot_serializes_then_appends_active_snapshot() -> None:
    cursor = RoutingCursor(registration=(True, None), snapshot=None)
    store, connection = _snapshot_store(cursor)

    result = store.mutate_snapshot(
        "example-consumer-pilot", lambda old: ({"sessions": [], "was": old}, "granted")
    )

    assert result == "granted"
    assert "pg_advisory_xact_lock" in cursor.executed[0][0]
    assert "FROM repositories" in cursor.executed[1][0]
    assert len(cursor.inserted) == 1
    assert connection.commits == 1


def test_mutate_snapshot_skips_append_when_state_hash_is_unchanged() -> None:
    state = {"sessions": []}
    encoded = json.dumps(state, sort_keys=True, separators=(",", ":"))
    state_hash = hashlib.sha256(encoded.encode()).hexdigest()
    cursor = RoutingCursor(registration=(True, None), snapshot=(encoded, state_hash))
    store, _ = _snapshot_store(cursor)

    result = store.mutate_snapshot("example-consumer-pilot", lambda old: (dict(old or {}), "noop"))

    assert result == "noop"
    assert cursor.inserted == []


def test_dsn_must_be_postgresql() -> None:
    with pytest.raises(ValueError):
        PostgresStore("sqlite:///tmp/test.db")


def test_transaction_commits_and_closes() -> None:
    cursor = FakeCursor()
    connection = FakeConnection(cursor)
    store = PostgresStore("postgresql://test", connect=lambda _: connection)
    with store.transaction() as tx:
        tx.execute("SELECT 1")
    assert connection.commits == 1
    assert connection.rollbacks == 0
    assert connection.closed


def test_transaction_rolls_back_and_closes() -> None:
    connection = FakeConnection(FakeCursor())
    store = PostgresStore("postgresql://test", connect=lambda _: connection)
    with pytest.raises(RuntimeError), store.transaction():
        raise RuntimeError("boom")
    assert connection.rollbacks == 1
    assert connection.commits == 0
    assert connection.closed


def test_migrations_take_lock_and_skip_applied(tmp_path: Path) -> None:
    (tmp_path / "0001_one.sql").write_text("BEGIN;\nSELECT 1;\nCOMMIT;\n")
    (tmp_path / "0002_two.sql").write_text("BEGIN;\nSELECT 2;\nCOMMIT;\n")
    cursor = FakeCursor(rows=[(1,)])
    connection = FakeConnection(cursor)
    store = PostgresStore("postgresql://test", connect=lambda _: connection)
    assert store.apply_migrations(tmp_path) == [2]
    queries = [query for query, _ in cursor.executed]
    assert any("pg_advisory_xact_lock" in query for query in queries)
    assert "SELECT 2;" in queries
    assert "SELECT 1;" not in queries


def test_down_migrations_are_never_applied_forward(tmp_path: Path) -> None:
    (tmp_path / "0001_one.sql").write_text("BEGIN;\nSELECT 'up';\nCOMMIT;\n")
    (tmp_path / "0001_one.down.sql").write_text("BEGIN;\nSELECT 'down';\nCOMMIT;\n")
    cursor = FakeCursor()
    store = PostgresStore("postgresql://test", connect=lambda _: FakeConnection(cursor))
    assert store.apply_migrations(tmp_path) == [1]
    queries = [query for query, _ in cursor.executed]
    assert "SELECT 'up';" in queries
    assert "SELECT 'down';" not in queries


def test_nontransactional_migration_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "0001_bad.sql").write_text("SELECT 1;")
    store = PostgresStore("postgresql://test", connect=lambda _: FakeConnection(FakeCursor()))
    with pytest.raises(MigrationError):
        store.apply_migrations(tmp_path)
