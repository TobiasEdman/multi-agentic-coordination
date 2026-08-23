from __future__ import annotations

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
