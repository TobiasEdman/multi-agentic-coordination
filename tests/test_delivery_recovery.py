"""Receiver succession preserves receipt identity without granting old sessions access."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
import uuid

import pytest

from agentic_task.delivery import DeliveryError, DurableRuntimeWatcher
from agentic_task.pilot_service import PostgresSnapshotBackend
from agentic_task.pilot_watcher import build_watcher
from agentic_task.postgres import PostgresStore
from agentic_task.remote import RemoteAPIError
from tests.test_delivery import (
    Clock,
    PROJECT,
    backend_actor,
    governance_backend,
    outbox,
    payload,
    runtime_receiver,
    sender,
    submitted_wakeup,
)
from tests.test_watcher_liveness import service as service
from tests.test_watcher_sessions import remote_runtime as remote_runtime


def advance(box: Any, clock: Any, record: Any, actor: Any, operation: str) -> Any:
    return getattr(box, operation)(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=actor,
        now=clock(),
    )


def recover(
    box: Any, clock: Any, session: str = "successor", prior: str = "session-receiver"
) -> Any:
    return box.recover_for_receiver(
        project_id=PROJECT,
        actor=sender("receiver", runtime="claude", session=session),
        previous_session_ids=frozenset({prior}),
        now=clock(),
    )


def test_recovery_keeps_signed_identity_and_requires_new_observation() -> None:
    clock = Clock()
    box = outbox(clock)
    record = submitted_wakeup(box, clock)
    old = sender("receiver", runtime="claude")
    box.read_for_receiver(project_id=PROJECT, actor=old, now=clock())
    clock.advance(1)
    assert len(recover(box, clock)) == 1
    assert recover(box, clock) == []  # Lost response: repeating recovery changes nothing.
    current = box.export_state()["records"][record["delivery_id"]]
    for key in ("delivery_id", "signature", "receiver", "payload", "expires_at"):
        assert current[key] == record[key]
    assert current["state"] == "submitted"
    assert box.read_for_receiver(project_id=PROJECT, actor=old, now=clock())[0] == []
    with pytest.raises(DeliveryError) as error:
        advance(box, clock, record, old, "acknowledge")
    assert error.value.code == "delivery_principal_mismatch"
    successor = sender("receiver", runtime="claude", session="successor")
    with pytest.raises(DeliveryError) as error:
        advance(box, clock, record, successor, "acknowledge")
    assert error.value.code == "delivery_not_observed"
    assert box.read_for_receiver(project_id=PROJECT, actor=successor, now=clock())[0]
    assert advance(box, clock, record, successor, "acknowledge")["state"] == "acknowledged"


@pytest.mark.parametrize("terminal", ["acknowledged", "dead_letter", "expired"])
def test_recovery_does_not_revive_terminal_or_expired_deliveries(terminal: str) -> None:
    clock = Clock()
    box = outbox(clock)
    record = submitted_wakeup(box, clock)
    old = sender("receiver", runtime="claude")
    if terminal == "acknowledged":
        box.read_for_receiver(project_id=PROJECT, actor=old, now=clock())
        advance(box, clock, record, old, "acknowledge")
    else:
        clock.advance(601)
        if terminal == "dead_letter":
            box.compact(now=clock())
    before = box.export_state()
    assert recover(box, clock) == []
    assert box.export_state() == before


def test_multiple_replacements_survive_restore_and_compaction() -> None:
    clock = Clock()
    box = outbox(clock)
    records = [submitted_wakeup(box, clock, suffix=str(i)) for i in range(3)]
    for session, prior in [("successor", "session-receiver"), ("successor-2", "successor")]:
        clock.advance(1)
        assert len(recover(box, clock, session, prior)) == 3
        restored = outbox(clock)
        restored.restore_state(box.export_state())
        box = restored
        box.compact(now=clock())
    received, _ = box.read_for_receiver(
        project_id=PROJECT,
        actor=sender("receiver", runtime="claude", session="successor-2"),
        now=clock(),
    )
    assert {r["delivery_id"] for r in received} == {r["delivery_id"] for r in records}
    assert all(r["receiver_binding"]["generation"] == 2 for r in received)


@pytest.mark.parametrize(
    "field,value",
    [
        ("signature", "hmac-sha256:" + "0" * 64),
        ("delivery_signature", "hmac-sha256:" + "0" * 64),
        ("delivery_id", "another-delivery"),
        ("generation", 7),
        ("previous_runtime_session", "another-session"),
        ("rebound_at", "2026-08-29T12:59:00Z"),
        ("receiver", {**runtime_receiver(), "runtime_principal": "agent-other"}),
        ("receiver", {**runtime_receiver(), "runtime_session": "attacker"}),
    ],
)
def test_restored_receiver_binding_rejects_tampering(field: str, value: Any) -> None:
    clock = Clock()
    box = outbox(clock)
    record = submitted_wakeup(box, clock)
    recover(box, clock)
    state = box.export_state()
    state["records"][record["delivery_id"]]["receiver_binding"][field] = value
    with pytest.raises(DeliveryError):
        outbox(clock).restore_state(state)


def test_legacy_snapshot_upgrade_and_version_downgrade_rejection() -> None:
    clock = Clock()
    box = outbox(clock)
    submitted_wakeup(box, clock)
    legacy = box.export_state()
    legacy["state_version"] = "1"
    restored = outbox(clock)
    restored.restore_state(legacy)
    assert restored.export_state()["state_version"] == "2"
    recover(restored, clock)
    forged = restored.export_state()
    forged["state_version"] = "1"
    with pytest.raises(DeliveryError, match="legacy state"):
        outbox(clock).restore_state(forged)


def queue(backend: Any, actor: Any, receiver: Any = None, suffix: str = "") -> Any:
    result = backend.request_delivery(
        {
            **actor,
            "request_id": "request" + suffix,
            "idempotency_key": "request" + suffix,
            "delivery_kind": "runtime_wakeup",
            "receiver": receiver or runtime_receiver(),
            "payload": {**payload(), "artifact_id": "artifact" + suffix},
        }
    )
    assert result["ok"], result
    result = backend.submit_delivery(
        {
            **actor,
            "request_id": "submit" + suffix,
            "idempotency_key": "submit" + suffix,
            "delivery_id": result["delivery_id"],
            "delivery_signature": result["signature"],
        }
    )
    assert result["ok"], result
    return result


def successor(backend: Any, identities: Any, *, stop: bool = True) -> Any:
    identity = identities["receiver"]
    if stop:
        assert backend.stop_session(
            {**backend_actor(identity, "correctness"), "request_id": "stop"}
        )["ok"]
    old = backend.export_state()["coordination"]["sessions"][identity.session_id]
    assert backend.start_session(
        {
            **old,
            "request_id": "start-successor",
            "session_id": "successor",
        }
    )["ok"]
    return backend_actor(replace(identity, session_id="successor"), "correctness")


def test_service_recovery_is_explicit_and_old_session_cannot_ack() -> None:
    clock = Clock()
    backend, identities = governance_backend(clock)
    record = queue(backend, backend_actor(identities["sender"], "proposer"))
    actor = successor(backend, identities)
    assert backend.read_deliveries(actor)["deliveries"] == []
    response = backend.read_deliveries({**actor, "recover_previous_sessions": True})
    assert response["ok"], response
    assert response["deliveries"][0]["delivery_id"] == record["delivery_id"]
    assert len(response["recovered_deliveries"]) == 1
    before = backend.export_state()["delivery_outbox"]
    denied = backend.acknowledge_delivery(
        {
            **backend_actor(identities["receiver"], "correctness"),
            "request_id": "stale-ack",
            "idempotency_key": "stale-ack",
            "delivery_id": record["delivery_id"],
            "delivery_signature": record["signature"],
        }
    )
    assert denied["error"]["code"] == "session_inactive"
    assert backend.export_state()["delivery_outbox"] == before
    assert any(e["event_type"] == "delivery.receiver_rebound" for e in before["events"])


def test_two_live_sessions_cannot_race_for_the_same_receiver_binding() -> None:
    clock = Clock()
    backend, identities = governance_backend(clock)
    queue(backend, backend_actor(identities["sender"], "proposer"))
    actor = successor(backend, identities, stop=False)
    before = backend.export_state()["delivery_outbox"]
    result = backend.read_deliveries({**actor, "recover_previous_sessions": True})
    assert result["error"]["code"] == "delivery_session_ambiguous"
    assert backend.export_state()["delivery_outbox"] == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("runtime", "codex"),
        ("runtime_principal", "agent-sender"),
        ("runtime_session", "unknown-session"),
    ],
)
def test_admission_rejects_inconsistent_runtime_receiver(field: str, value: str) -> None:
    clock = Clock()
    backend, identities = governance_backend(clock)
    before = backend.export_state()["delivery_outbox"]
    result = backend.request_delivery(
        {
            **backend_actor(identities["sender"], "proposer"),
            "request_id": "wrong-runtime",
            "idempotency_key": "wrong-runtime",
            "delivery_kind": "runtime_wakeup",
            "payload": payload(),
            "receiver": {**runtime_receiver(), field: value},
        }
    )
    assert result["error"]["code"] == "delivery_receiver_binding_mismatch"
    assert backend.export_state()["delivery_outbox"] == before


def test_legacy_wrong_runtime_is_dead_lettered_without_poisoning_valid_recovery() -> None:
    clock = Clock()
    backend, identities = governance_backend(clock)
    # Before admission validated the catalogue, this was an ordinary accepted
    # signed envelope. Construct it via the old storage-neutral entry point.
    box = backend._delivery_outbox
    bad = box.request(
        project_id=PROJECT,
        delivery_kind="runtime_wakeup",
        sender=sender(),
        receiver={**runtime_receiver(), "runtime": "codex"},
        payload=payload(),
        now=clock(),
    )
    advance(box, clock, bad, sender(), "submit")
    good = queue(backend, backend_actor(identities["sender"], "proposer"))
    legacy = box.export_state()
    legacy["state_version"] = "1"
    box.restore_state(legacy)
    actor = successor(backend, identities)
    request = {**actor, "recover_previous_sessions": True, "limit": 1}
    first = backend.read_deliveries(request)
    assert first["ok"], first
    assert first["deliveries"] == []
    quarantined = box.export_state()["records"][bad["delivery_id"]]
    assert quarantined["state"] == "dead_letter"
    assert quarantined["last_error"] == "delivery_receiver_binding_mismatch"
    assert quarantined["signature"] == bad["signature"]
    second = backend.read_deliveries(request)
    assert second["ok"], second
    assert second["deliveries"][0]["delivery_id"] == good["delivery_id"]


@pytest.mark.parametrize(
    "field",
    [
        "project_id",
        "agent_principal_id",
        "human_principal_id",
        "delegation_root_id",
        "device_id",
        "clone_id",
        "worktree_id",
        "runtime",
        "model",
        "roles",
    ],
)
def test_recovery_cannot_cross_a_changed_source_binding(field: str) -> None:
    clock = Clock()
    backend, identities = governance_backend(clock)
    queue(backend, backend_actor(identities["sender"], "proposer"))
    actor = successor(backend, identities)
    # Model a prior session in a different authoritative context. This changes
    # only the stored source; the current caller remains fully authenticated.
    prior = backend._coordination._sessions[identities["receiver"].session_id]
    prior[field] = ["monitor"] if field == "roles" else "other-" + str(prior[field])
    before = backend.export_state()["delivery_outbox"]
    result = backend.read_deliveries({**actor, "recover_previous_sessions": True})
    assert result["ok"], result
    assert result["deliveries"] == result["recovered_deliveries"] == []
    assert backend.export_state()["delivery_outbox"] == before


@pytest.mark.parametrize(
    "extra",
    [
        {"limit": 0},
        {"limit": True},
        {"after_event_id": "bad"},
        {"recover_previous_sessions": "true"},
        {"recover_previous_sessions": 1},
    ],
)
def test_invalid_poll_does_not_rebind(extra: Any) -> None:
    clock = Clock()
    backend, identities = governance_backend(clock)
    queue(backend, backend_actor(identities["sender"], "proposer"))
    actor = successor(backend, identities)
    before = backend.export_state()["delivery_outbox"]
    assert not backend.read_deliveries({**actor, "recover_previous_sessions": True, **extra})["ok"]
    assert backend.export_state()["delivery_outbox"] == before


@pytest.mark.parametrize("lost_after_commit", [False, True])
def test_http_replacement_reuses_handled_receipt_after_lost_ack(
    remote_runtime: Any,
    monkeypatch: pytest.MonkeyPatch,
    lost_after_commit: bool,
) -> None:
    clock, backend, remote, env, identity, provision = remote_runtime
    _, identities = governance_backend(clock)
    record = queue(backend, backend_actor(identities["sender"], "proposer"))
    effects = []
    original_ack = remote.acknowledge_delivery

    def lost(request: Any) -> Any:
        if lost_after_commit:
            assert original_ack(request)["ok"]
        raise OSError("injected lost response")

    monkeypatch.setattr(remote, "acknowledge_delivery", lost)
    watcher = DurableRuntimeWatcher(
        remote,
        project_id=PROJECT,
        journal_root=Path(env["AGENTIC_WATCHER_JOURNAL_ROOT"]),
        wake=lambda delivery: effects.append(delivery["delivery_id"]),
    )
    with pytest.raises(OSError, match="lost response"):
        watcher.poll_once()
    assert effects == [record["delivery_id"]]
    assert remote.stop_session({})["ok"]
    with pytest.raises(RemoteAPIError):
        remote.read_deliveries({"recover_previous_sessions": True})
    provision("successor")
    monkeypatch.setattr(remote, "acknowledge_delivery", original_ack)
    resumed, _ = build_watcher(env, backend=remote)
    # The real watcher is configured with /usr/bin/true; replace the receiver
    # callback with the same measured fixture effect, not a model execution.
    resumed._wake = lambda delivery: effects.append(delivery["delivery_id"])
    assert resumed.poll_once() == (0 if lost_after_commit else 1)
    assert resumed.poll_once() == 0
    assert effects == [record["delivery_id"]]
    final = backend.export_state()["delivery_outbox"]["records"][record["delivery_id"]]
    assert final["state"] == "acknowledged"
    assert final["expires_at"] == record["expires_at"]


def test_factory_restore_recovery_rolls_back_and_survives_new_service(service: Any) -> None:
    source, backend, store, factory, new_factory = service
    receiver = {
        **runtime_receiver(),
        "runtime_principal": "agent-correct",
        "runtime_session": "session-correct",
    }
    record = queue(backend, source.actor("proposer"), receiver)
    old = store.snapshot["backend"]["coordination"]["sessions"]["session-correct"]
    assert backend.stop_session({**source.actor("correct"), "request_id": "stop-correct"})["ok"]
    assert backend.start_session({**old, "request_id": "successor", "session_id": "successor"})[
        "ok"
    ]
    actor = source.actor("correct", session_id="successor")
    before = copy.deepcopy(store.snapshot)
    store.fail_commit = True
    with pytest.raises(RuntimeError, match="rollback"):
        backend.read_deliveries({**actor, "recover_previous_sessions": True})
    assert store.snapshot == before
    store.fail_commit = False
    assert (
        len(backend.read_deliveries({**actor, "recover_previous_sessions": True})["deliveries"])
        == 1
    )
    restarted = PostgresSnapshotBackend(store, PROJECT, new_factory())
    response = restarted.read_deliveries({**actor, "recover_previous_sessions": True})
    assert response["ok"], response
    assert response["recovered_deliveries"] == []
    assert response["deliveries"][0]["delivery_id"] == record["delivery_id"]
    assert response["deliveries"][0]["receiver_binding"]["generation"] == 1


@pytest.mark.skipif(
    not os.environ.get("AGENTIC_TEST_POSTGRES_DSN"),
    reason="AGENTIC_TEST_POSTGRES_DSN not configured",
)
def test_real_postgres_recovery_concurrent_retry_rollback_and_restart(service: Any) -> None:
    import psycopg
    from psycopg import sql

    admin_dsn = os.environ["AGENTIC_TEST_POSTGRES_DSN"]
    database = "agentic_receiver_" + uuid.uuid4().hex
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    dsn = urlsplit(admin_dsn)._replace(path="/" + database).geturl()
    try:
        store = PostgresStore(dsn)
        assert store.apply_migrations(Path(__file__).parents[1] / "migrations") == [1, 2, 3, 4, 5, 6, 7, 8]
        with store.transaction() as cursor:
            cursor.execute(
                "INSERT INTO organizations(id, name) VALUES ('recovery-test', 'Recovery test')"
            )
            cursor.execute(
                "INSERT INTO repositories(project_id, organization_id, canonical_remote, "
                "service_identity, target_branch, enabled) VALUES (%s,%s,%s,%s,%s,true)",
                (
                    PROJECT,
                    "recovery-test",
                    "https://github.com/TobiasEdman/example-consumer",
                    "github-app:recovery-test",
                    "main",
                ),
            )
        source, _, memory_store, factory, new_factory = service
        store.mutate_snapshot(PROJECT, lambda _: (memory_store.snapshot, None))
        backend = PostgresSnapshotBackend(store, PROJECT, factory)
        receiver = {
            **runtime_receiver(),
            "runtime_principal": "agent-correct",
            "runtime_session": "session-correct",
        }
        records = [queue(backend, source.actor("proposer"), receiver, str(i)) for i in range(3)]
        assert len(backend.read_deliveries(source.actor("correct"))["deliveries"]) == 3
        old = store.latest_snapshot(PROJECT)["backend"]["coordination"]["sessions"][
            "session-correct"
        ]
        assert backend.stop_session({**source.actor("correct"), "request_id": "stop-correct"})["ok"]
        assert backend.start_session({**old, "request_id": "successor", "session_id": "successor"})[
            "ok"
        ]
        actor = source.actor("correct", session_id="successor")
        request = {**actor, "recover_previous_sessions": True, "limit": 1}
        before = store.latest_snapshot(PROJECT)

        def rolled_back(snapshot: Any) -> Any:
            transient = factory.restore(snapshot["backend"])
            assert len(transient.read_deliveries(request)["recovered_deliveries"]) == 1
            snapshot["backend"] = transient.export_state()
            raise RuntimeError("injected recovery rollback")

        with pytest.raises(RuntimeError, match="recovery rollback"):
            store.mutate_snapshot(PROJECT, rolled_back)
        assert store.latest_snapshot(PROJECT) == before
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(backend.read_deliveries, request) for _ in range(2)]
            responses = [future.result() for future in futures]
        assert all(response["ok"] for response in responses)
        assert [len(response["recovered_deliveries"]) for response in responses] == [1, 1]
        assert all(len(response["deliveries"]) == 1 for response in responses)
        restarted = PostgresSnapshotBackend(PostgresStore(dsn), PROJECT, new_factory())
        response = restarted.read_deliveries({**request, "limit": 100})
        assert response["ok"], response
        assert len(response["recovered_deliveries"]) == 1
        assert {r["delivery_id"] for r in response["deliveries"]} == {
            r["delivery_id"] for r in records
        }
        assert all(r["receiver_binding"]["generation"] == 1 for r in response["deliveries"])
        for record in records:
            assert (
                restarted.acknowledge_delivery(
                    {
                        **actor,
                        "request_id": "ack-" + record["delivery_id"],
                        "idempotency_key": "ack-" + record["delivery_id"],
                        "delivery_id": record["delivery_id"],
                        "delivery_signature": record["signature"],
                    }
                )["state"]
                == "acknowledged"
            )
        assert restarted.read_deliveries(request)["deliveries"] == []
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
