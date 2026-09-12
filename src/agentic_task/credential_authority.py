"""Current database authority for bearer claims, independent of token signatures."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from typing import Any

from agentic_task.auth import CredentialClaims, CredentialError
from agentic_task.postgres import Cursor, PostgresStore


class PostgresCredentialAuthority:
    """Fence rotated roots and their assignment children by current session scope.

    The HTTP check is an early refusal. Authoritative operations call
    require_current with the cursor and snapshot under the project lock, so a
    request authenticated before rotation cannot commit after it.
    """

    def __init__(self, store: PostgresStore, project_id: str) -> None:
        self._store = store
        self._project_id = project_id

    @staticmethod
    def _actor(claims: CredentialClaims) -> dict[str, Any]:
        actor = asdict(claims)
        actor["roles"] = list(claims.roles)
        return actor

    def is_current(self, claims: CredentialClaims) -> bool:
        return self.actor_is_current(self._actor(claims))

    def actor_is_current(self, actor: Mapping[str, Any]) -> bool:
        try:
            with self._store.transaction() as cursor:
                snapshot = None
                if actor.get("assignment_id") is not None:
                    from agentic_task.session_persistence import read_head

                    if read_head(cursor, self._project_id) is None:
                        cursor.execute(
                            "SELECT state FROM coordination_snapshots WHERE project_id = %s "
                            "ORDER BY sequence DESC LIMIT 1",
                            (self._project_id,),
                        )
                        row = cursor.fetchone()
                        snapshot = row[0] if row else None
                        if isinstance(snapshot, str):
                            snapshot = json.loads(snapshot)
                return self._current(cursor, snapshot, actor)
        except Exception:
            return False

    def require_current(
        self,
        cursor: Cursor,
        snapshot: Mapping[str, Any] | None,
        claims: CredentialClaims,
    ) -> None:
        try:
            current = self._current(cursor, snapshot, self._actor(claims))
        except Exception as exc:
            raise CredentialError("credential authority unavailable") from exc
        if not current:
            raise CredentialError("credential is no longer current")

    def _root(
        self,
        cursor: Cursor,
        credential_id: str,
    ) -> tuple[dict[str, Any], datetime] | None:
        cursor.execute(
            "SELECT c.agent_principal_id,c.human_principal_id,c.project_id,"
            "c.delegation_root_id,c.token_session_id,c.roles,c.scope_hash,r.organization_id,"
            "(c.revoked_at IS NULL AND c.expires_at > clock_timestamp() "
            "AND a.enabled AND h.disabled_at IS NULL AND d.revoked_at IS NULL "
            "AND s.stopped_at IS NULL AND s.credential_id=c.id "
            "AND s.agent_principal_id=c.agent_principal_id AND s.project_id=c.project_id "
            "AND a.human_principal_id=c.human_principal_id "
            "AND a.delegation_root_id=c.delegation_root_id "
            "AND d.human_principal_id=c.human_principal_id "
            "AND h.organization_id=r.organization_id AND a.organization_id=r.organization_id "
            "AND r.enabled AND r.emergency_stopped_at IS NULL),"
            "clock_timestamp(),c.expires_at "
            "FROM credentials c JOIN repositories r ON r.project_id=c.project_id "
            "JOIN agent_principals a ON a.id=c.agent_principal_id "
            "JOIN human_principals h ON h.id=c.human_principal_id "
            "JOIN devices d ON d.id=a.device_id JOIN sessions s ON s.id=c.token_session_id "
            "WHERE c.id=%s AND c.project_id=%s",
            (credential_id, self._project_id),
        )
        row = cursor.fetchone()
        if row is None or row[8] is not True:
            return None
        roles = json.loads(row[5]) if isinstance(row[5], str) else row[5]
        scope = {
            "agent_principal_id": row[0],
            "human_principal_id": row[1],
            "project_id": row[2],
            "delegation_root_id": row[3],
            "session_id": row[4],
            "roles": roles,
            "organization_id": row[7],
            "credential_id": credential_id,
        }
        encoded = json.dumps(scope, sort_keys=True, separators=(",", ":"))
        if hashlib.sha256(encoded.encode()).hexdigest() != row[6]:
            return None
        return {**scope, "expires_at": row[10]}, row[9]

    def _current(
        self,
        cursor: Cursor,
        snapshot: Mapping[str, Any] | None,
        actor: Mapping[str, Any],
    ) -> bool:
        if actor.get("project_id") != self._project_id:
            return False
        credential_id = actor.get("credential_id")
        if not isinstance(credential_id, str) or not credential_id:
            return False
        assignment_id = actor.get("assignment_id")
        submission_id = actor.get("submission_id")
        if (assignment_id is None) != (submission_id is None):
            return False
        record = None
        if assignment_id is not None:
            from agentic_task.session_persistence import read_head, record as indexed_record

            backend = snapshot.get("backend", {}) if isinstance(snapshot, Mapping) else {}
            records = (
                backend.get("assignment_credentials", {}) if isinstance(backend, Mapping) else {}
            )
            record = records.get(credential_id) if isinstance(records, Mapping) else None
            if read_head(cursor, self._project_id) is not None:
                record = indexed_record(
                    cursor, self._project_id, "assignment_credentials", credential_id,
                )
            if not isinstance(record, Mapping) or record.get("revoked_at") is not None:
                return False
            credential_id = record.get("parent_credential_id")
            if not isinstance(credential_id, str) or not credential_id:
                return False
        root = self._root(cursor, credential_id)
        if root is None:
            return False
        scope, now = root
        scope_expiry = scope.pop("expires_at")
        for field, value in scope.items():
            if field in {"credential_id", "roles"} and record is not None:
                continue
            if actor.get(field) != value:
                return False
        if record is not None:
            if (
                record.get("assignment_id") != assignment_id
                or record.get("submission_id") != submission_id
                or actor.get("roles") != [record.get("role")]
                or record.get("role") not in scope["roles"]
                or any(
                    record.get(field) != scope[field]
                    for field in (
                        "agent_principal_id",
                        "delegation_root_id",
                        "session_id",
                    )
                )
            ):
                return False
            expiry = record.get("expires_at")
            if not isinstance(expiry, str):
                return False
            assignment_expiry = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
            if assignment_expiry.tzinfo is None:
                return False
            # A scoped token may outlive its parent token. The parent must
            # still be live at every use (checked above), while this token's
            # encoded lifetime is bounded by its own immutable issuance record.
            scope_expiry = assignment_expiry
        if scope_expiry <= now:
            return False
        expires_at = actor.get("expires_at", actor.get("credential_expires_at"))
        if expires_at is not None:
            if isinstance(expires_at, bool) or not isinstance(expires_at, int):
                return False
            token_expiry = datetime.fromtimestamp(expires_at, timezone.utc)
            if token_expiry <= now or token_expiry > scope_expiry:
                return False
        return True
