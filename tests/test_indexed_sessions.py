"""Production PostgreSQL heartbeat persistence, migration and fencing probes."""

from __future__ import annotations

from contextlib import contextmanager
import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from agentic_task import pilot_provisioning as provisioner, pilot_service as pilot
from agentic_task.auth import CredentialError
from agentic_task.backend import PROTOCOL_VERSION
from agentic_task.governance_backend import GovernanceCoordinationBackend
from agentic_task.postgres import lock_project
from agentic_task.remote import RemoteAPIError
from agentic_task.session_persistence import IndexedSessionPersistence, encoded, record, read_head
from tests.test_credential_fencing import PROJECT, claims, production as production_fixture
from tests.test_participant_watchers import participants as participants
from tests.test_watcher_liveness import service as service


@contextmanager
def refusal(code: str) -> Any:
    with pytest.raises(RemoteAPIError) as failure:
        yield
    assert failure.value.code == code


@pytest.fixture
def production(tmp_path: Path) -> Any:
    yield from production_fixture.__wrapped__(tmp_path)


@pytest.fixture
def indexed(production: Any) -> Any:
    production.backend._indexed_sessions = IndexedSessionPersistence(production.backend)
    return production


def heartbeat(p: Any, request_id: str = "indexed-heartbeat", **extra: Any) -> dict[str, Any]:
    return p.old.heartbeat(
        {**p.start, "require_session_binding": True, "request_id": request_id, **extra}
    )


def session(p: Any) -> dict[str, Any]:
    with p.store.transaction() as cursor:
        return record(cursor, PROJECT, "sessions", claims(p.token).session_id)


def counts(p: Any) -> tuple[int, int, int]:
    with p.store.transaction() as cursor:
        cursor.execute(
            "SELECT (SELECT count(*) FROM coordination_snapshots),"
            "(SELECT count(*) FROM coordination_replay),"
            "(SELECT count(*) FROM coordination_audit)"
        )
        return cursor.fetchone()


@contextmanager
def forbid_snapshot_reads(p: Any) -> Any:
    connect = p.store._connect

    class Trace(list):
        read_bytes = 0

    queries = Trace()

    class Cursor:
        def __init__(self, cursor: Any) -> None:
            self.cursor = cursor

        def execute(self, query: Any, params: Any = ()) -> Any:
            queries.append(str(query))
            normalized = str(query).lower()
            assert not ("select state" in normalized and "coordination_snapshots" in normalized)
            assert "insert into coordination_snapshots" not in normalized
            return self.cursor.execute(query, params)

        def fetchone(self) -> Any:
            value = self.cursor.fetchone()
            queries.read_bytes += len(json.dumps(value, default=str).encode())
            return value

        def fetchall(self) -> Any:
            value = self.cursor.fetchall()
            queries.read_bytes += len(json.dumps(value, default=str).encode())
            return value

        def __getattr__(self, name: str) -> Any:
            return getattr(self.cursor, name)

    class Connection:
        def __init__(self, connection: Any) -> None:
            self.connection = connection

        def cursor(self) -> Any:
            return Cursor(self.connection.cursor())

        def __getattr__(self, name: str) -> Any:
            return getattr(self.connection, name)

    p.store._connect = lambda dsn: Connection(connect(dsn))
    try:
        yield queries
    finally:
        p.store._connect = connect


def test_heartbeat_has_no_business_snapshot_io_or_export(indexed: Any, monkeypatch: Any) -> None:
    p = indexed
    p.old.start_session(p.start)
    before = counts(p)

    def poisoned(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("business snapshot export on heartbeat")

    monkeypatch.setattr(GovernanceCoordinationBackend, "export_state", poisoned)
    with forbid_snapshot_reads(p) as queries:
        response = heartbeat(p)
    assert response["session_binding"]["session_id"] == claims(p.token).session_id
    assert counts(p) == (before[0], before[1] + 1, before[2] + 1)
    assert len(queries) < 30


@pytest.mark.parametrize("reverse", [False, True])
def test_legacy_approval_order_history_upgrades_once(
    indexed: Any, monkeypatch: Any, reverse: bool,
) -> None:
    """Keep both old hashes immutable while advancing to canonical state."""
    from agentic_task.approval import ApprovalEngine

    p = indexed
    # Keep the authenticated request identical across the format transition.
    app = p.old._transport.app
    evidence = dict(app._policy_evidence_resolver())
    monkeypatch.setattr(app, "_policy_evidence_resolver", lambda: dict(evidence))
    current_export = ApprovalEngine.export_state
    request = {**p.start, "request_id": "canonical-start", "idempotency_key": "canonical-start"}

    def legacy_export(engine: Any) -> dict[str, Any]:
        state = current_export(engine)
        state["state_version"] = "1"
        for worker in state["workers"]["__tuple__"]:
            worker["fields"]["roles"]["__frozenset__"].sort(
                key=lambda item: item["value"], reverse=reverse,
            )
        return state

    with monkeypatch.context() as legacy:
        legacy.setattr(ApprovalEngine, "export_state", legacy_export)
        original = p.old.start_session(request)
        assert original["ok"]

    # Model a prior binary which emitted the same roles in the other order.
    # Append history through the writer fence, then advance its current head.
    with p.store.transaction() as cursor:
        head = read_head(cursor, PROJECT)
        assert head is not None
        cursor.execute(
            "SELECT state FROM coordination_snapshots WHERE sequence=%s",
            (head["sequence"],),
        )
        older = cursor.fetchone()[0]
        if isinstance(older, str):
            older = json.loads(older)
        changed = copy.deepcopy(older)
        assert changed["backend"]["approval"]["state_version"] == "1"
        roles = next(
            worker["fields"]["roles"]["__frozenset__"]
            for worker in changed["backend"]["approval"]["workers"]["__tuple__"]
            if len(worker["fields"]["roles"]["__frozenset__"]) > 1
        )
        roles.reverse()
        body = encoded(changed)
        digest = hashlib.sha256(body.encode()).hexdigest()
        assert digest != head["hash"]
        cursor.execute(
            "INSERT INTO coordination_snapshots(project_id,state,state_hash,storage_version,"
            "publication_writer,merge_recovery_writer) VALUES (%s,%s::json,%s,3,1,1) "
            "RETURNING sequence",
            (PROJECT, body, digest),
        )
        legacy_sequence = cursor.fetchone()[0]
        cursor.execute(
            "UPDATE coordination_heads SET snapshot_sequence=%s,snapshot_hash=%s "
            "WHERE project_id=%s",
            (legacy_sequence, digest, PROJECT),
        )
        cursor.execute(
            "SELECT sequence,state::text,state_hash FROM coordination_snapshots "
            "ORDER BY sequence"
        )
        old_rows = cursor.fetchall()

    first = p.old.start_session(request)
    assert first == original
    with p.store.transaction() as cursor:
        upgraded = read_head(cursor, PROJECT)
        assert upgraded["sequence"] > legacy_sequence
        assert upgraded["hash"] not in {row[2] for row in old_rows}
        cursor.execute(
            "SELECT sequence,state::text,state_hash FROM coordination_snapshots "
            "ORDER BY sequence"
        )
        new_rows = cursor.fetchall()
    assert new_rows[:-1] == old_rows
    assert len(new_rows) == len(old_rows) + 1
    assert json.loads(new_rows[-1][1])["backend"]["approval"]["state_version"] == "2"

    p.backend._indexed_sessions = IndexedSessionPersistence(p.backend)
    assert p.old.start_session(request) == first
    assert heartbeat(p, "after-upgrade-restart")["ok"]
    assert counts(p)[0] == len(new_rows)
    with p.store.transaction() as cursor:
        assert read_head(cursor, PROJECT)["sequence"] == upgraded["sequence"]


def test_replay_and_cross_operation_conflict_survive_restart(indexed: Any) -> None:
    p = indexed
    p.old.start_session(p.start)
    first = heartbeat(p)
    after = counts(p), session(p)
    p.backend._indexed_sessions = IndexedSessionPersistence(p.backend)
    assert heartbeat(p) == first
    assert (counts(p), session(p)) == after
    with refusal("idempotency_conflict"):
        p.old.stop_session({"request_id": "indexed-heartbeat"})
    assert (counts(p), session(p)) == after


def test_changed_heartbeat_payload_conflicts(indexed: Any) -> None:
    p = indexed
    p.old.start_session(p.start)
    heartbeat(p)
    before = counts(p), session(p)
    # Legacy versus strict shares the same core request-ID namespace.
    with refusal("idempotency_conflict"):
        p.old.heartbeat({"request_id": "indexed-heartbeat"})
    assert (counts(p), session(p)) == before


def test_normal_operation_observes_latest_lease_without_copying_it_back(indexed: Any) -> None:
    p = indexed
    p.old.start_session(p.start)
    heartbeat(p)
    current = session(p)
    p.old.read_deliveries({"request_id": "ordinary-after-heartbeat"})
    assert session(p) == current
    snapshot = p.store.latest_snapshot(PROJECT)
    assert snapshot["state_version"] == "3"
    for field in (
        "sessions",
        "identities",
        "revoked_credentials",
        "credential_index",
        "idempotency",
        "audit_events",
    ):
        assert field not in snapshot["backend"]["coordination"]
    assert "assignment_credentials" not in snapshot["backend"]
    with p.store.transaction() as cursor:
        lock_project(cursor, PROJECT)
        assert provisioner._coordination_sessions(cursor)[current["session_id"]] == current
    with pytest.raises(provisioner.ProvisioningError, match="stopped or expired"):
        p.rotate()
    p.old.stop_session({"request_id": "stop-current-session"})
    assert session(p)["status"] == "stopped"
    with refusal("session_inactive"):
        heartbeat(p, "after-stop")
    p.rotate()
    with pytest.raises(CredentialError):
        p.backend.invoke_authenticated("heartbeat", {}, claims(p.token))


def test_v2_migration_preserves_replay_audit_and_opaque_nul(production: Any) -> None:
    p = production
    p.old.start_session(p.start)
    response = heartbeat(p)
    legacy = p.store.latest_snapshot(PROJECT)
    legacy["backend"]["coordination"]["idempotency"]["opaque"] = {
        "operation": "send_message",
        "fingerprint": '{"opaque":"\\u0000"}',
        "response": {"ok": False, "opaque": "\0"},
    }
    p.store.mutate_snapshot(PROJECT, lambda _: (legacy, None))
    original_session = copy.deepcopy(legacy["backend"]["coordination"]["sessions"])
    original_audit = legacy["backend"]["coordination"]["audit_events"]
    p.backend._indexed_sessions = IndexedSessionPersistence(p.backend)
    assert heartbeat(p) == response
    assert session(p) == original_session[claims(p.token).session_id]
    with p.store.transaction() as cursor:
        cursor.execute("SELECT event FROM coordination_audit ORDER BY sequence")
        assert [row[0] for row in cursor.fetchall()] == original_audit
        cursor.execute("SELECT record FROM coordination_replay WHERE request_id='opaque'")
        assert cursor.fetchone()[0]["response"]["opaque"] == "\0"
    audit = p.old.audit_query({"after_audit_id": original_audit[-2]["audit_id"], "limit": 1})
    assert audit["events"] == [{**original_audit[-1], "audit_source": "coordination"}]


def test_v3_refuses_old_writers_and_downgrade(indexed: Any) -> None:
    p = indexed
    p.old.start_session(p.start)
    old = p.backend._dump(p.factory.create())
    with pytest.raises(Exception, match="v3 writer"):
        p.store.mutate_snapshot(PROJECT, lambda _: (old, None))
    with pytest.raises(pilot.ConfigurationError, match="incompatible"):
        p.backend._load(p.store.latest_snapshot(PROJECT))
    down = (Path(__file__).parents[1] / "migrations/0005_indexed_coordination.down.sql").read_text()
    from agentic_task.postgres import _transaction_body

    with pytest.raises(Exception, match="cannot downgrade"):
        with p.store.transaction() as cursor:
            cursor.execute(_transaction_body(down))
    assert heartbeat(p)["ok"] is True


@pytest.mark.parametrize("fail_after", ["session", "replay", "audit", "head"])
def test_partial_write_rolls_back_atomically(indexed: Any, fail_after: str) -> None:
    p = indexed
    p.old.start_session(p.start)
    before = counts(p), session(p)
    connect = p.store._connect
    needle = {
        "session": "INSERT INTO coordination_records",
        "replay": "INSERT INTO coordination_replay",
        "audit": "INSERT INTO coordination_audit",
        "head": "UPDATE coordination_heads",
    }[fail_after]

    class Cursor:
        def __init__(self, cursor: Any) -> None:
            self.cursor = cursor

        def execute(self, query: Any, params: Any = ()) -> Any:
            result = self.cursor.execute(query, params)
            if needle in str(query):
                raise RuntimeError("injected transaction failure")
            return result

        def __getattr__(self, name: str) -> Any:
            return getattr(self.cursor, name)

    class Connection:
        def __init__(self, conn: Any) -> None:
            self.conn = conn

        def cursor(self) -> Any:
            return Cursor(self.conn.cursor())

        def __getattr__(self, name: str) -> Any:
            return getattr(self.conn, name)

    p.store._connect = lambda dsn: Connection(connect(dsn))
    try:
        with pytest.raises(Exception):
            heartbeat(p)
    finally:
        p.store._connect = connect
    assert (counts(p), session(p)) == before
    assert heartbeat(p)["ok"] is True


def test_heartbeat_query_count_independent_of_unrelated_history(indexed: Any) -> None:
    p = indexed
    p.old.start_session(p.start)
    with forbid_snapshot_reads(p) as small:
        heartbeat(p, "small")
    # Seed 10,000 opaque archived responses. The heartbeat must still fetch
    # only its own context and must never read the business snapshot.
    with p.store.transaction() as cursor:
        lock_project(cursor, PROJECT)
        cursor.execute(
            "INSERT INTO coordination_replay(project_id,request_id,record) "
            "SELECT %s,'historical-'||i,%s::json FROM generate_series(1,10000) i",
            (
                PROJECT,
                encoded(
                    {
                        "operation": "send_message",
                        "fingerprint": "{}",
                        "response": {"ok": True, "padding": "x" * 1000},
                    }
                ),
            ),
        )
    with forbid_snapshot_reads(p) as large:
        heartbeat(p, "large")
    assert len(large) == len(small)
    assert large.read_bytes <= small.read_bytes + 64


def test_never_started_issuance_session_is_not_a_live_lease(indexed: Any) -> None:
    p = indexed
    p.old.capabilities()
    with p.store.transaction() as cursor:
        assert read_head(cursor, PROJECT) is not None
        cursor.execute("SELECT count(*) FROM coordination_records WHERE collection='sessions'")
        assert cursor.fetchone()[0] == 0
    with refusal("session_not_found"):
        heartbeat(p)


def test_runtime_grants_and_immutable_session_binding(indexed: Any) -> None:
    p = indexed
    p.old.start_session(p.start)
    pilot.require_runtime_database_privileges(p.store)
    state = session(p)
    for field in ("credential_id", "agent_principal_id", "started_at", "worktree_id"):
        changed = {**state, field: "forged"}
        with pytest.raises(Exception, match="binding is immutable"):
            with p.store.transaction() as cursor:
                cursor.execute(
                    "UPDATE coordination_records SET state=%s::json WHERE collection='sessions'",
                    (encoded(changed),),
                )
    with p.store.transaction() as cursor:
        cursor.execute("SET LOCAL ROLE agentic_runtime")
        cursor.execute("SELECT count(*) FROM coordination_audit")
    for table in ("coordination_audit", "coordination_replay", "audit_events"):
        with pytest.raises(Exception, match="permission denied"):
            with p.store.transaction() as cursor:
                cursor.execute("SET LOCAL ROLE agentic_runtime")
                cursor.execute("DELETE FROM " + table)


def test_assignment_bearer_authorization_uses_indexed_record(indexed: Any) -> None:
    from dataclasses import asdict
    from datetime import datetime, timezone
    from agentic_task.auth import CredentialIssuer
    from tests.test_credential_fencing import KEY

    p = indexed
    p.old.start_session(p.start)
    parent = claims(p.token)
    scope = {
        name: getattr(parent, name)
        for name in (
            "organization_id",
            "project_id",
            "human_principal_id",
            "agent_principal_id",
            "delegation_root_id",
            "session_id",
        )
    }
    child_token = CredentialIssuer(KEY).issue(
        **scope,
        credential_id="indexed-assignment",
        roles=[parent.roles[0]],
        assignment_id="indexed-assignment-1",
        submission_id="indexed-submission-1",
        ttl_seconds=200,
    )
    child = claims(child_token)
    value = {
        "parent_credential_id": parent.credential_id,
        "agent_principal_id": parent.agent_principal_id,
        "delegation_root_id": parent.delegation_root_id,
        "session_id": parent.session_id,
        "role": child.roles[0],
        "assignment_id": child.assignment_id,
        "submission_id": child.submission_id,
        "expires_at": datetime.fromtimestamp(child.expires_at, timezone.utc).isoformat(),
        "revoked_at": None,
    }
    with p.store.transaction() as cursor:
        lock_project(cursor, PROJECT)
        cursor.execute(
            "INSERT INTO coordination_records(project_id,collection,record_id,state) "
            "VALUES (%s,'assignment_credentials',%s,%s::json)",
            (PROJECT, child.credential_id, encoded(value)),
        )
    # Auth accepts the scoped bearer; core heartbeat continues to refuse using
    # an assignment credential in place of its parent polling credential.
    client = p.remote(child_token)
    with forbid_snapshot_reads(p):
        assert p.authority.is_current(child)
        assert not pilot.assignment_aware_revocation_check(p.store)(child.credential_id)
        with refusal("session_credential_mismatch"):
            client._send(
                method="POST",
                path="/v1/heartbeat",
                body={
                    "request_id": "assignment-heartbeat",
                    "protocol_version": PROTOCOL_VERSION,
                    "idempotency_key": "assignment-heartbeat",
                },
                request_id="assignment-heartbeat",
                idempotency_key="assignment-heartbeat",
                mutation_context=True,
            )
        with p.store.transaction() as cursor:
            p.authority.require_current(cursor, None, child)
    changed = asdict(child)
    changed["roles"] = list(child.roles)
    changed["assignment_id"] = "other"
    assert not p.authority.actor_is_current(changed)


def test_persisted_legacy_failure_replays_after_restart(indexed: Any) -> None:
    p = indexed
    p.old.start_session(p.start)
    # Invalid session identity is a persisted core failure, not a bearer failure.
    request = {
        "project_id": PROJECT,
        "session_id": "not-registered",
        "credential_id": claims(p.token).credential_id,
        "request_id": "failed-heartbeat",
    }
    first = p.backend.invoke_authenticated("heartbeat", request, claims(p.token))
    assert first["error"]["code"] == "session_not_found"
    before = counts(p), session(p)
    restarted = pilot.PostgresSnapshotBackend(
        p.store,
        PROJECT,
        p.factory,
        credential_authority=p.authority,
        indexed_sessions=True,
    )
    assert restarted.invoke_authenticated("heartbeat", request, claims(p.token)) == first
    assert (counts(p), session(p)) == before


@pytest.mark.parametrize("status", ["expired", "stopped"])
def test_migration_does_not_revive_ended_sessions(production: Any, status: str) -> None:
    p = production
    p.old.start_session(p.start)
    if status == "stopped":
        p.old.stop_session({})
    state = p.store.latest_snapshot(PROJECT)
    old = state["backend"]["coordination"]["sessions"][claims(p.token).session_id]
    if status == "expired":
        old["expires_at"] = "2020-01-01T00:00:00Z"
        p.store.mutate_snapshot(PROJECT, lambda _: (state, None))
    p.backend._indexed_sessions = IndexedSessionPersistence(p.backend)
    with refusal("session_expired" if status == "expired" else "session_inactive"):
        heartbeat(p)
    assert session(p) == old


def test_malformed_legacy_history_rolls_back_activation(production: Any) -> None:
    p = production
    p.old.start_session(p.start)
    state = p.store.latest_snapshot(PROJECT)
    state["backend"]["coordination"]["counters"]["audit"] += 1
    p.store.mutate_snapshot(PROJECT, lambda _: (state, None))
    before = counts(p)
    p.backend._indexed_sessions = IndexedSessionPersistence(p.backend)
    with pytest.raises(RuntimeError, match="history/counter mismatch"):
        p.backend.capabilities()
    assert counts(p) == before
    with p.store.transaction() as cursor:
        assert read_head(cursor, PROJECT) is None


def test_authenticated_request_waiting_for_lock_is_fenced_after_rotation(
    indexed: Any,
    monkeypatch: Any,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from agentic_task import session_persistence

    p = indexed
    p.old.start_session(p.start)
    reached, release = threading.Event(), threading.Event()
    original = session_persistence.lock_project

    def pause(cursor: Any, project: str) -> None:
        if threading.current_thread().name.startswith("stale-indexed"):
            reached.set()
            assert release.wait(5)
        original(cursor, project)

    monkeypatch.setattr(session_persistence, "lock_project", pause)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="stale-indexed") as pool:
        future = pool.submit(heartbeat, p)
        try:
            assert reached.wait(5)
            p.old.stop_session({})
            p.rotate()
            before = counts(p), session(p)
        finally:
            release.set()
        with refusal("authentication_failed"):
            future.result(timeout=5)
    assert (counts(p), session(p)) == before


def test_heartbeat_holds_same_lock_as_rotation(indexed: Any, monkeypatch: Any) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time

    p = indexed
    p.old.start_session(p.start)
    reached, release = threading.Event(), threading.Event()
    original = p.authority.require_current

    def pause(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        reached.set()
        assert release.wait(5)

    monkeypatch.setattr(p.authority, "require_current", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        renewing = pool.submit(heartbeat, p)
        try:
            assert reached.wait(5)
            rotating = pool.submit(p.rotate)
            deadline = time.monotonic() + 3
            blocked = False
            while time.monotonic() < deadline:
                with p.store.transaction() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                        "AND wait_event='advisory'"
                    )
                    blocked = cursor.fetchone()[0] > 0
                if blocked or rotating.done():
                    break
                time.sleep(0.01)
            assert blocked
        finally:
            release.set()
        assert renewing.result(timeout=5)["ok"] is True
        with pytest.raises(provisioner.ProvisioningError, match="stopped or expired"):
            rotating.result(timeout=5)


def test_migration_and_live_operations_run_as_runtime_role(indexed: Any) -> None:
    p = indexed
    connect = p.store._connect

    def runtime_connection(dsn: str) -> Any:
        conn = connect(dsn)
        conn.execute("SET ROLE agentic_runtime")
        return conn

    p.store._connect = runtime_connection
    try:
        p.old.start_session(p.start)
        first = heartbeat(p)
        assert heartbeat(p) == first
        p.old.read_deliveries({})
        assert p.old.audit_query({"event_types": ["session.heartbeat"]})["events"]
        p.old.stop_session({})
    finally:
        p.store._connect = connect
    assert session(p)["status"] == "stopped"


def test_new_factory_restart_preserves_lease_but_requires_fresh_poll(indexed: Any) -> None:
    from agentic_task.credential_authority import PostgresCredentialAuthority
    from agentic_task.postgres import PostgresStore
    from tests.test_credential_fencing import KEY

    p = indexed
    p.old.start_session(p.start)
    first = heartbeat(p)
    p.old.read_deliveries({})
    assert p.backend.capabilities()["features"]["live_watcher_sessions"]
    before = session(p)
    store = PostgresStore(p.store._dsn)
    authority = PostgresCredentialAuthority(store, PROJECT)
    factory = pilot.GovernanceBackendFactory(
        p.factory.catalog,
        KEY,
        canonical_remote=p.factory.canonical_remote,
        active_binding_signing_key=KEY,
        watcher_credential_current=authority.actor_is_current,
    )
    restarted = pilot.PostgresSnapshotBackend(
        store,
        PROJECT,
        factory,
        credential_authority=authority,
        indexed_sessions=True,
    )
    assert restarted.capabilities()["features"]["live_watcher_sessions"] == []
    p.old._transport.app._backend = restarted
    assert heartbeat(p) == first
    assert session(p) == before
    assert restarted.capabilities()["features"]["live_watcher_sessions"] == []
    p.old.read_deliveries({})
    assert restarted.capabilities()["features"]["live_watcher_sessions"]


def test_four_participant_leases_and_proofs_survive_many_ttls(
    production: Any,
    participants: Any,
) -> None:
    from tests.test_participant_watchers import PEOPLE, sessions
    from tests.test_watcher_liveness import poll

    p = production
    source, _, memory, factory, new_factory = participants
    p.store.mutate_snapshot(PROJECT, lambda _: (memory.snapshot, None))
    backend = pilot.PostgresSnapshotBackend(p.store, PROJECT, factory, indexed_sessions=True)
    bindings = memory.snapshot["backend"]["coordination"]["sessions"]
    for index in range(12):
        source.clock.advance(60)
        for name in PEOPLE:
            request = {
                **source.actor(name),
                **{
                    key: bindings[f"session-{name}"][key]
                    for key in (
                        "clone_id",
                        "worktree_id",
                        "runtime",
                        "model",
                        "roles",
                    )
                },
                "require_session_binding": True,
                "request_id": f"lease-{index}-{name}",
            }
            result = backend.heartbeat(request)
            assert result["ok"], result
            assert poll(source, backend, name)["ok"]
    assert sessions(backend) == {f"session-{name}" for name in PEOPLE}
    restarted = pilot.PostgresSnapshotBackend(
        p.store, PROJECT, new_factory(), indexed_sessions=True
    )
    assert sessions(restarted) == set()
    assert poll(source, restarted, "proposer")["ok"]
    assert sessions(restarted) == {"session-proposer"}


def test_indexed_receiver_recovery_preserves_receipt_and_ack_after_restart(
    production: Any,
    service: Any,
) -> None:
    from tests.test_delivery_recovery import queue, runtime_receiver

    p = production
    source, _, memory, factory, new_factory = service
    p.store.mutate_snapshot(PROJECT, lambda _: (memory.snapshot, None))
    backend = pilot.PostgresSnapshotBackend(p.store, PROJECT, factory, indexed_sessions=True)
    receiver = {
        **runtime_receiver(),
        "runtime_principal": "agent-correct",
        "runtime_session": "session-correct",
    }
    delivery = queue(backend, source.actor("proposer"), receiver)
    old = memory.snapshot["backend"]["coordination"]["sessions"]["session-correct"]
    assert backend.stop_session({**source.actor("correct"), "request_id": "stop-old"})["ok"]
    assert backend.start_session({**old, "session_id": "successor", "request_id": "start-new"})[
        "ok"
    ]
    actor = source.actor("correct", session_id="successor")
    recovered = backend.read_deliveries({**actor, "recover_previous_sessions": True})
    assert recovered["ok"], recovered
    assert len(recovered["recovered_deliveries"]) == 1
    restarted = pilot.PostgresSnapshotBackend(
        p.store, PROJECT, new_factory(), indexed_sessions=True
    )
    response = restarted.read_deliveries({**actor, "recover_previous_sessions": True})
    assert response["recovered_deliveries"] == []
    assert response["deliveries"][0]["delivery_id"] == delivery["delivery_id"]
    assert response["deliveries"][0]["receiver_binding"]["generation"] == 1
    assert (
        restarted.acknowledge_delivery(
            {
                **actor,
                "request_id": "ack-recovered",
                "idempotency_key": "ack-recovered",
                "delivery_id": delivery["delivery_id"],
                "delivery_signature": delivery["signature"],
            }
        )["state"]
        == "acknowledged"
    )


def test_refreshed_policy_observation_replays_but_changed_policy_conflicts(indexed: Any) -> None:
    p = indexed
    p.old.start_session(p.start)
    app = p.old._transport.app
    evidence = dict(app._policy_evidence_resolver())
    app._policy_evidence_resolver = lambda: dict(evidence)
    first = heartbeat(p)
    before = counts(p), session(p)
    evidence["verified_at"] -= 1
    evidence["expires_at"] -= 1
    assert heartbeat(p) == first
    assert (counts(p), session(p)) == before
    with p.store.transaction() as cursor:
        cursor.execute(
            "SELECT record FROM coordination_replay WHERE request_id='indexed-heartbeat'"
        )
        original = cursor.fetchone()[0]
    request = json.loads(original["fingerprint"])
    request["_service_policy_evidence"]["policy_hash"] = "f" * 64
    result = p.backend.invoke_authenticated("heartbeat", request, claims(p.token))
    assert result["error"]["code"] == "idempotency_conflict"
    assert (counts(p), session(p)) == before


def test_v2_replay_uses_raw_fingerprint_after_policy_observation_refresh(production: Any) -> None:
    p = production
    p.old.start_session(p.start)
    app = p.old._transport.app
    evidence = dict(app._policy_evidence_resolver())
    app._policy_evidence_resolver = lambda: dict(evidence)
    first = heartbeat(p)
    old_fingerprint = p.store.latest_snapshot(PROJECT)["backend"]["coordination"]["idempotency"][
        "indexed-heartbeat"
    ]["fingerprint"]
    evidence["verified_at"] -= 1
    evidence["expires_at"] -= 1
    p.backend._indexed_sessions = IndexedSessionPersistence(p.backend)
    assert heartbeat(p) == first
    with p.store.transaction() as cursor:
        cursor.execute(
            "SELECT record FROM coordination_replay WHERE request_id='indexed-heartbeat'"
        )
        assert cursor.fetchone()[0]["fingerprint"] == old_fingerprint


@pytest.mark.parametrize(
    "left,right",
    [
        ({"value": True}, {"value": 1}),
        ({"value": 1}, {"value": 1.0}),
        ({}, {"_service_policy_evidence": {}}),
        ({"_service_policy_evidence": None}, {"_service_policy_evidence": {}}),
        (
            {"_service_policy_evidence": {"nested": {"verified_at": 1}}},
            {"_service_policy_evidence": {"nested": {"verified_at": 2}}},
        ),
        (
            {"_authenticated_actor": {"session_id": "old"}},
            {"_authenticated_actor": {"session_id": "new"}},
        ),
    ],
)
def test_heartbeat_replay_preserves_nonfreshness_json_distinctions(left: Any, right: Any) -> None:
    from agentic_task.coordination import _same_heartbeat_request

    assert not _same_heartbeat_request(encoded(left), encoded(right))


@pytest.mark.parametrize("bad", ["{", "null", "[]", '"value"'])
def test_malformed_heartbeat_fingerprint_remains_a_conflict(bad: str) -> None:
    from agentic_task.coordination import _same_heartbeat_request

    assert not _same_heartbeat_request(bad, "{}")
