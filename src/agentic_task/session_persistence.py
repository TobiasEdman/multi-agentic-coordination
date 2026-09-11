"""Indexed live authority and append-only core ledger for the production pilot.

Every operation holds the same project lock as credential rotation. Business
snapshots contain no copies of canonical context or core history after v3
activation. Heartbeats use only point reads and transaction-local buffers.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from typing import Any

from agentic_task.coordination import InMemoryCoordinationBackend
from agentic_task.postgres import Cursor, PostgresStore, lock_project

CORE_COLLECTIONS = ("sessions", "identities", "credential_index", "revoked_credentials")
COLLECTIONS = (*CORE_COLLECTIONS, "assignment_credentials")


def encoded(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def decoded(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def read_head(cursor: Cursor, project_id: str) -> dict[str, Any] | None:
    cursor.execute(
        "SELECT state_version,snapshot_sequence,snapshot_hash,config,audit_counter "
        "FROM coordination_heads WHERE project_id=%s",
        (project_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    if row[0] != "3":
        raise RuntimeError("unsupported indexed coordination authority")
    return {"sequence": row[1], "hash": row[2], "config": decoded(row[3]), "audit": row[4]}


def record(cursor: Cursor, project_id: str, collection: str, key: str) -> Any:
    cursor.execute(
        "SELECT state FROM coordination_records "
        "WHERE project_id=%s AND collection=%s AND record_id=%s",
        (project_id, collection, key),
    )
    row = cursor.fetchone()
    # json scalars are decoded by psycopg, so do not json.loads scalar strings.
    return row[0] if row else None


def records(cursor: Cursor, project_id: str, collection: str) -> dict[str, Any]:
    cursor.execute(
        "SELECT record_id,state FROM coordination_records WHERE project_id=%s AND collection=%s",
        (project_id, collection),
    )
    return dict(cursor.fetchall())


class CoreLedger:
    def __init__(self, cursor: Cursor, project_id: str) -> None:
        self.cursor, self.project_id = cursor, project_id

    def replay(self, request_id: str) -> Mapping[str, Any] | None:
        self.cursor.execute(
            "SELECT record FROM coordination_replay WHERE project_id=%s AND request_id=%s",
            (self.project_id, request_id),
        )
        row = self.cursor.fetchone()
        return decoded(row[0]) if row else None

    def audit_events(
        self,
        project_id: str,
        after: str | None,
        event_types: list[str] | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        if project_id != self.project_id:
            return []
        clauses, params = ["project_id=%s"], [project_id]
        if after:
            clauses.append('audit_id > %s COLLATE "C"')
            params.append(after)
        if event_types is not None:
            clauses.append("event_type = ANY(%s)")
            params.append(event_types)
        params.append(limit)
        self.cursor.execute(
            "SELECT event FROM coordination_audit WHERE "
            + " AND ".join(clauses)
            + " ORDER BY sequence LIMIT %s",
            tuple(params),
        )
        return [decoded(row[0]) for row in self.cursor.fetchall()]

    def append(self, core: Mapping[str, Any]) -> None:
        for request_id, value in core["idempotency"].items():
            if (
                not isinstance(value, Mapping)
                or not isinstance(value.get("operation"), str)
                or not isinstance(value.get("fingerprint"), str)
                or not isinstance(value.get("response"), Mapping)
            ):
                raise RuntimeError("malformed core replay record")
            self.cursor.execute(
                "INSERT INTO coordination_replay(project_id,request_id,record) VALUES (%s,%s,%s::json)",
                (self.project_id, request_id, encoded(value)),
            )
        for event in core["audit_events"]:
            audit_id = event["audit_id"]
            sequence = int(audit_id.removeprefix("audit-"))
            if audit_id != f"audit-{sequence:08d}" or event["project_id"] != self.project_id:
                raise RuntimeError("malformed core audit record")
            self.cursor.execute(
                "INSERT INTO coordination_audit(project_id,sequence,audit_id,event_type,event) "
                "VALUES (%s,%s,%s,%s,%s::json)",
                (self.project_id, sequence, audit_id, event["event_type"], encoded(event)),
            )


class IndexedSessionPersistence:
    """Production adapter; legacy snapshot-only adapters remain v2 consumers."""

    def __init__(self, owner: Any) -> None:
        self.owner = owner
        self.store: PostgresStore = owner._store
        self.project = owner._project_id

    def _configuration(self, core: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "worker_catalog_hash": self.owner._factory.catalog.raw_hash,
            "repository_binding_hash": self.owner._factory.repository_binding_hash,
            **{
                key: core[key]
                for key in (
                    "state_version",
                    "protocol_version",
                    "session_ttl_seconds",
                    "max_lease_seconds",
                )
            },
        }

    def _check_head(self, cursor: Cursor, head: Mapping[str, Any]) -> None:
        config = head["config"]
        if (
            config["worker_catalog_hash"] != self.owner._factory.catalog.raw_hash
            or config["repository_binding_hash"] != self.owner._factory.repository_binding_hash
        ):
            raise RuntimeError("indexed authority differs from provisioning")
        cursor.execute(
            "SELECT sequence FROM coordination_snapshots WHERE project_id=%s "
            "ORDER BY sequence DESC LIMIT 1",
            (self.project,),
        )
        row = cursor.fetchone()
        if row is None or row[0] != head["sequence"]:
            raise RuntimeError("indexed authority checkpoint diverged")

    @staticmethod
    def _collections(state: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        core = state["coordination"]
        return {
            **{key: dict(core[key]) for key in CORE_COLLECTIONS if key != "revoked_credentials"},
            "revoked_credentials": {key: True for key in core["revoked_credentials"]},
            "assignment_credentials": dict(state["assignment_credentials"]),
        }

    def _flush_records(
        self,
        cursor: Cursor,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
    ) -> None:
        for collection, values in after.items():
            old = before.get(collection, {})
            if set(old) - set(values):
                raise RuntimeError("canonical coordination records cannot be removed")
            for key, value in values.items():
                if key in old and old[key] == value:
                    continue
                cursor.execute(
                    "INSERT INTO coordination_records(project_id,collection,record_id,state) "
                    "VALUES (%s,%s,%s,%s::json) ON CONFLICT (project_id,collection,record_id) "
                    "DO UPDATE SET state=EXCLUDED.state",
                    (self.project, collection, key, encoded(value)),
                )

    @staticmethod
    def _strip(state: Mapping[str, Any]) -> dict[str, Any]:
        stripped = copy.deepcopy(dict(state))
        core = stripped["coordination"]
        for key in (*CORE_COLLECTIONS, "idempotency", "audit_events"):
            core.pop(key)
        core["counters"].pop("audit")
        stripped.pop("assignment_credentials")
        return stripped

    def _snapshot(self, state: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "state_version": "3",
            "worker_catalog_hash": self.owner._factory.catalog.raw_hash,
            "repository_binding_hash": self.owner._factory.repository_binding_hash,
            "backend": self._strip(state),
        }

    def _write_snapshot(
        self, cursor: Cursor, state: Mapping[str, Any], head: dict[str, Any]
    ) -> None:
        body = encoded(self._snapshot(state))
        digest = hashlib.sha256(body.encode()).hexdigest()
        if head.get("hash") == digest:
            return
        cursor.execute(
            "INSERT INTO coordination_snapshots(project_id,state,state_hash,storage_version,"
            "publication_writer,merge_recovery_writer) VALUES (%s,%s::json,%s,3,1,1) "
            "RETURNING sequence",
            (self.project, body, digest),
        )
        head.update(sequence=cursor.fetchone()[0], hash=digest)

    def _migrate(self, cursor: Cursor) -> dict[str, Any]:
        cursor.execute(
            "SELECT state FROM coordination_snapshots WHERE project_id=%s "
            "ORDER BY sequence DESC LIMIT 1",
            (self.project,),
        )
        row = cursor.fetchone()
        legacy = decoded(row[0]) if row else None
        # The existing strict v2 factory validation runs before any write.
        backend = self.owner._load(legacy)
        state = backend.export_state()
        core = state["coordination"]
        counter = core["counters"]["audit"]
        ids = [event["audit_id"] for event in core["audit_events"]]
        if ids != [f"audit-{index:08d}" for index in range(1, counter + 1)]:
            raise RuntimeError("core audit history/counter mismatch")
        head = {"config": self._configuration(core), "audit": counter}
        # Insert the stripped checkpoint before the head activates the writer fence.
        self._write_snapshot(cursor, state, head)
        cursor.execute(
            "INSERT INTO coordination_heads(project_id,state_version,snapshot_sequence,"
            "snapshot_hash,config,audit_counter) VALUES (%s,'3',%s,%s,%s::json,%s)",
            (self.project, head["sequence"], head["hash"], encoded(head["config"]), counter),
        )
        self._flush_records(cursor, {}, self._collections(state))
        CoreLedger(cursor, self.project).append(core)
        return head

    def _hydrate(
        self,
        state: dict[str, Any],
        context: Mapping[str, Any],
        head: Mapping[str, Any],
    ) -> dict[str, Any]:
        core = state["coordination"]
        for key in CORE_COLLECTIONS:
            core[key] = list(context[key]) if key == "revoked_credentials" else context[key]
        core.update(idempotency={}, audit_events=[])
        core["counters"]["audit"] = head["audit"]
        state["assignment_credentials"] = context["assignment_credentials"]
        return state

    def _heartbeat_context(self, cursor: Cursor, request: Mapping[str, Any]) -> dict[str, Any]:
        context: dict[str, Any] = {name: {} for name in COLLECTIONS}
        # Actor fields are selected from authenticated context by the same
        # governance helper used for validation. They are lookup keys only.
        actor = request.get("_authenticated_actor", request)
        if not isinstance(actor, Mapping):
            actor = {}
        for collection, field in (("sessions", "session_id"), ("identities", "agent_principal_id")):
            key = actor.get(field)
            if isinstance(key, str):
                value = record(cursor, self.project, collection, key)
                if value is not None:
                    context[collection][key] = value
        session = next(iter(context["sessions"].values()), {})
        credential_id = session.get("credential_id")
        if isinstance(credential_id, str):
            revoked = record(cursor, self.project, "revoked_credentials", credential_id)
            if revoked is not None:
                context["revoked_credentials"][credential_id] = revoked
        key = actor.get("credential_id")
        if isinstance(key, str):
            value = record(cursor, self.project, "assignment_credentials", key)
            if value is not None:
                context["assignment_credentials"][key] = value
        return context

    def invoke(
        self, operation: str, request: Mapping[str, Any], claims: Any = None
    ) -> Mapping[str, Any]:
        with self.store.transaction() as cursor:
            lock_project(cursor, self.project)
            cursor.execute(
                "SELECT enabled,emergency_stopped_at FROM repositories WHERE project_id=%s",
                (self.project,),
            )
            registration = cursor.fetchone()
            if registration is None or not registration[0] or registration[1] is not None:
                raise RuntimeError("repository_authority_inactive")
            head = read_head(cursor, self.project)
            # Authorize before migration too, so a rejected bearer cannot write.
            authority = self.owner._credential_authority
            if authority is not None and operation != "capabilities":
                if head is None:
                    cursor.execute(
                        "SELECT state FROM coordination_snapshots WHERE project_id=%s "
                        "ORDER BY sequence DESC LIMIT 1",
                        (self.project,),
                    )
                    row = cursor.fetchone()
                    authority.require_current(cursor, decoded(row[0]) if row else None, claims)
                else:
                    authority.require_current(cursor, None, claims)
            if head is None:
                head = self._migrate(cursor)
            self._check_head(cursor, head)
            ledger = CoreLedger(cursor, self.project)
            heartbeat = operation == "heartbeat"
            if heartbeat:
                context = self._heartbeat_context(cursor, request)
                core = InMemoryCoordinationBackend().export_state()
                core.update(
                    {
                        key: head["config"][key]
                        for key in (
                            "state_version",
                            "protocol_version",
                            "session_ttl_seconds",
                            "max_lease_seconds",
                        )
                    }
                )
                state = self._hydrate({"coordination": core}, context, head)
                coordination = InMemoryCoordinationBackend.from_state(state["coordination"])
                backend = self.owner._factory.create().heartbeat_view(
                    coordination,
                    state["assignment_credentials"],
                )
            else:
                context = {name: records(cursor, self.project, name) for name in COLLECTIONS}
                cursor.execute(
                    "SELECT state FROM coordination_snapshots WHERE project_id=%s AND sequence=%s",
                    (self.project, head["sequence"]),
                )
                snapshot = decoded(cursor.fetchone()[0])
                if snapshot.get("state_version") != "3":
                    raise RuntimeError("indexed authority requires v3 checkpoint")
                state = self._hydrate(snapshot["backend"], context, head)
                backend = self.owner._factory.restore(state)
                coordination = backend._coordination

            resolver = self.owner._policy_evidence_resolver

            def current_pre_cas_authority() -> Mapping[str, Any]:
                if authority is not None:
                    authority.require_current(cursor, None, claims)
                if resolver is not None:
                    evidence: Mapping[str, Any] = resolver()
                else:
                    candidate = request.get("_service_policy_evidence")
                    evidence = candidate if isinstance(candidate, Mapping) else {}
                if authority is not None:
                    authority.require_current(cursor, None, claims)
                return evidence

            def final_pre_cas_authority() -> None:
                if authority is not None:
                    authority.require_current(cursor, None, claims)

            if operation != "capabilities" and (
                authority is not None or resolver is not None
            ):
                backend._service_pre_cas_guard = current_pre_cas_authority
                backend._service_final_cas_guard = final_pre_cas_authority
            coordination.attach_history(ledger)
            result = (
                backend.capabilities()
                if operation == "capabilities"
                else getattr(backend, operation)(request)
            )
            if not heartbeat:
                # Outside governance._mutate's partial-error boundary: any
                # producer failure rolls back review, records and snapshot.
                self.owner._project_publications(cursor, backend, operation, request, result)
            # Heartbeat never exports governance/business state.
            state = (
                {
                    "coordination": coordination.export_state(),
                    "assignment_credentials": context["assignment_credentials"],
                }
                if heartbeat
                else backend.export_state()
            )
            self._flush_records(cursor, context, self._collections(state))
            ledger.append(state["coordination"])
            if not heartbeat:
                self._write_snapshot(cursor, state, head)
            cursor.execute(
                "UPDATE coordination_heads SET snapshot_sequence=%s,snapshot_hash=%s,audit_counter=%s "
                "WHERE project_id=%s",
                (
                    head["sequence"],
                    head["hash"],
                    state["coordination"]["counters"]["audit"],
                    self.project,
                ),
            )
            return result

    def read_backend(self, cursor: Cursor) -> Any:
        """Read full committed history under the caller's project transaction."""
        head = read_head(cursor, self.project)
        if head is None:
            cursor.execute(
                "SELECT state FROM coordination_snapshots WHERE project_id=%s "
                "ORDER BY sequence DESC LIMIT 1", (self.project,),
            )
            row = cursor.fetchone()
            return self.owner._load(decoded(row[0])) if row else None
        self._check_head(cursor, head)
        context = {name: records(cursor, self.project, name) for name in COLLECTIONS}
        cursor.execute(
            "SELECT state FROM coordination_snapshots WHERE project_id=%s AND sequence=%s",
            (self.project, head["sequence"]),
        )
        snapshot = decoded(cursor.fetchone()[0])
        if snapshot.get("state_version") != "3":
            raise RuntimeError("indexed authority requires v3 checkpoint")
        return self.owner._factory.restore(self._hydrate(snapshot["backend"], context, head))

    def settle_merge_recovery(
        self,
        source: Mapping[str, Any],
        observation: Any,
        *,
        service_identity: str,
        settled_at: Any,
        policy_evidence: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Apply one service-owned historical settlement without worker claims."""

        with self.store.transaction() as cursor:
            lock_project(cursor, self.project)
            cursor.execute(
                "SELECT enabled,emergency_stopped_at FROM repositories WHERE project_id=%s",
                (self.project,),
            )
            registration = cursor.fetchone()
            if registration is None or not registration[0] or registration[1] is not None:
                raise RuntimeError("repository_authority_inactive")
            head = read_head(cursor, self.project)
            if head is None:
                head = self._migrate(cursor)
            self._check_head(cursor, head)
            context = {name: records(cursor, self.project, name) for name in COLLECTIONS}
            cursor.execute(
                "SELECT state FROM coordination_snapshots WHERE project_id=%s AND sequence=%s",
                (self.project, head["sequence"]),
            )
            snapshot = decoded(cursor.fetchone()[0])
            if snapshot.get("state_version") != "3":
                raise RuntimeError("indexed authority requires v3 checkpoint")
            state = self._hydrate(snapshot["backend"], context, head)
            backend = self.owner._factory.restore(state)
            if self.owner._merge_recovery is None:
                raise RuntimeError("merge_recovery_disabled")
            checked = self.owner._merge_recovery.authorize_current(
                cursor,
                backend,
                str(source.get("authorization_id", "")),
                policy_evidence,
            )
            config, committed, _, recorded = checked
            if (
                config.service_identity != service_identity
                or committed != source
                or recorded != observation
            ):
                raise RuntimeError("merge_recovery_settlement_authority_changed")
            coordination = backend._coordination
            ledger = CoreLedger(cursor, self.project)
            coordination.attach_history(ledger)
            result = backend.reconcile_observed_merge(
                source,
                observation,
                service_identity=service_identity,
                settled_at=settled_at,
            )
            self.owner._project_publications(
                cursor, backend, "merge_recovery", {}, result
            )
            state = backend.export_state()
            self._flush_records(cursor, context, self._collections(state))
            ledger.append(state["coordination"])
            self._write_snapshot(cursor, state, head)
            cursor.execute(
                "UPDATE coordination_heads SET snapshot_sequence=%s,snapshot_hash=%s,"
                "audit_counter=%s WHERE project_id=%s",
                (
                    head["sequence"],
                    head["hash"],
                    state["coordination"]["counters"]["audit"],
                    self.project,
                ),
            )
            return result
