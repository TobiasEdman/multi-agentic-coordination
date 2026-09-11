"""PostgreSQL migration and transactional state helpers for the pilot service."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Protocol, TypeVar


class Cursor(Protocol):
    def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any: ...
    def fetchone(self) -> tuple[Any, ...] | None: ...


class Connection(Protocol):
    def cursor(self) -> Any: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def close(self) -> None: ...


Connect = Callable[[str], Connection]
Result = TypeVar("Result")


def psycopg_connect(dsn: str) -> Connection:
    """Import psycopg lazily so local-only CLI mode keeps working without it."""
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - depends on service extra
        raise RuntimeError("PostgreSQL service support requires psycopg") from exc
    return psycopg.connect(dsn)  # type: ignore[no-any-return]


class MigrationError(RuntimeError):
    pass


class PostgresStore:
    def __init__(self, dsn: str, *, connect: Connect = psycopg_connect) -> None:
        if not dsn.startswith(("postgresql://", "postgres://")):
            raise ValueError("PostgreSQL DSN required")
        self._dsn = dsn
        self._connect = connect

    @contextmanager
    def transaction(self) -> Iterator[Cursor]:
        connection = self._connect(self._dsn)
        cursor = connection.cursor()
        try:
            yield cursor
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def apply_migrations(self, migration_dir: Path) -> list[int]:
        """Apply each numbered migration once under a database advisory lock."""
        applied: list[int] = []
        with self.transaction() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", (_migration_lock_id(),))
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT clock_timestamp())"
            )
            cursor.execute("SELECT version FROM schema_migrations ORDER BY version")
            existing = _all_first_column(cursor)
            paths = (
                path
                for path in migration_dir.glob("[0-9][0-9][0-9][0-9]_*.sql")
                if not path.name.endswith(".down.sql")
            )
            for path in sorted(paths):
                version = int(path.name.split("_", 1)[0])
                if version in existing:
                    continue
                sql = path.read_text()
                if "BEGIN;" not in sql or "COMMIT;" not in sql:
                    raise MigrationError(f"migration is not transactional: {path.name}")
                cursor.execute(_transaction_body(sql))
                applied.append(version)
                existing.add(version)
        return applied

    def registered_repository(self, project_id: str) -> dict[str, Any] | None:
        with self.transaction() as cursor:
            cursor.execute(
                "SELECT project_id, organization_id, service_identity, canonical_remote, "
                "git_host_repository_id, target_branch, enabled, active_policy_commit, "
                "active_policy_hash, policy_version, emergency_stopped_at "
                "FROM repositories WHERE project_id = %s",
                (project_id,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return dict(
            zip(
                (
                    "project_id",
                    "organization_id",
                    "service_identity",
                    "canonical_remote",
                    "git_host_repository_id",
                    "target_branch",
                    "enabled",
                    "active_policy_commit",
                    "active_policy_hash",
                    "policy_version",
                    "emergency_stopped_at",
                ),
                row,
                strict=True,
            )
        )

    def credential_revoked(self, credential_id: str) -> bool:
        with self.transaction() as cursor:
            cursor.execute(
                "SELECT revoked_at IS NOT NULL OR expires_at <= clock_timestamp() "
                "FROM credentials WHERE id = %s",
                (credential_id,),
            )
            row = cursor.fetchone()
        return row is None or bool(row[0])

    def latest_snapshot(self, project_id: str) -> dict[str, Any] | None:
        with self.transaction() as cursor:
            cursor.execute(
                "SELECT state FROM coordination_snapshots WHERE project_id = %s "
                "ORDER BY sequence DESC LIMIT 1",
                (project_id,),
            )
            row = cursor.fetchone()
        return _json_object(row[0]) if row else None

    def mutate_snapshot(
        self,
        project_id: str,
        mutation: Callable[[dict[str, Any] | None], tuple[Mapping[str, Any], Result]],
        *,
        authorize: Callable[[Cursor, dict[str, Any] | None], None] | None = None,
        project_result: Callable[[Cursor, Mapping[str, Any], Result], None] | None = None,
    ) -> Result:
        """Serialize one project transition and append its immutable snapshot."""
        with self.transaction() as cursor:
            lock_project(cursor, project_id)
            cursor.execute(
                "SELECT enabled, emergency_stopped_at FROM repositories WHERE project_id = %s",
                (project_id,),
            )
            registration = cursor.fetchone()
            if registration is None:
                raise RuntimeError("repository_not_registered")
            if not registration[0] or registration[1] is not None:
                raise RuntimeError("repository_authority_inactive")
            cursor.execute(
                "SELECT state, state_hash FROM coordination_snapshots WHERE project_id = %s "
                "ORDER BY sequence DESC LIMIT 1 FOR UPDATE",
                (project_id,),
            )
            previous = cursor.fetchone()
            old_state = _json_object(previous[0]) if previous else None
            if authorize is not None:
                authorize(cursor, old_state)
            new_state, result = mutation(old_state)
            if project_result is not None:
                project_result(cursor, new_state, result)
            encoded = json.dumps(new_state, sort_keys=True, separators=(",", ":"))
            state_hash = hashlib.sha256(encoded.encode()).hexdigest()
            if previous is None or previous[1] != state_hash:
                if project_result is None:
                    # Legacy/default generation; activation's DB trigger denies
                    # this path. Also supports pre-activation schema migration.
                    cursor.execute(
                        "INSERT INTO coordination_snapshots(project_id,state,state_hash) VALUES (%s,%s::json,%s)",
                        (project_id, encoded, state_hash),
                    )
                else:
                    cursor.execute(
                        "INSERT INTO coordination_snapshots(project_id,state,state_hash,"
                        "publication_writer,merge_recovery_writer) VALUES (%s,%s::json,%s,1,1)",
                        (project_id, encoded, state_hash),
                    )
            return result


def _all_first_column(cursor: Cursor) -> set[int]:
    fetchall = getattr(cursor, "fetchall", None)
    if fetchall is None:
        rows: list[tuple[Any, ...]] = []
        while (row := cursor.fetchone()) is not None:
            rows.append(row)
    else:
        rows = fetchall()
    return {int(row[0]) for row in rows}


def _migration_lock_id() -> int:
    digest = hashlib.sha256(b"multi-agentic-schema-migrations").digest()[:8]
    return int.from_bytes(digest, "big", signed=True)


def lock_project(cursor: Cursor, project_id: str) -> None:
    """One lock domain for coordination transitions and credential rotation."""
    cursor.execute("SELECT pg_advisory_xact_lock(%s)", (_project_lock_id(project_id),))


def _project_lock_id(project_id: str) -> int:
    digest = hashlib.sha256(f"project:{project_id}".encode()).digest()[:8]
    return int.from_bytes(digest, "big", signed=True)


def _json_object(value: object) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise RuntimeError("stored coordination state is not a JSON object")
    return value


def _transaction_body(sql: str) -> str:
    """Keep the migration human-runnable while the runner owns its transaction."""
    lines = sql.splitlines()
    if not lines or lines[0].strip().upper() != "BEGIN;":
        raise MigrationError("migration must begin with BEGIN;")
    index = len(lines) - 1
    while index >= 0 and not lines[index].strip():
        index -= 1
    if index < 0 or lines[index].strip().upper() != "COMMIT;":
        raise MigrationError("migration must end with COMMIT;")
    return "\n".join(lines[1:index])
