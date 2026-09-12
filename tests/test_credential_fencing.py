"""Operator rotation fences stale bearers under real PostgreSQL concurrency."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
import uuid

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agentic_task.auth import CredentialError, CredentialIssuer, CredentialVerifier
from agentic_task.approval import AgentIdentity, Role
from agentic_task.credential_authority import PostgresCredentialAuthority
from agentic_task import pilot_provisioning as provisioner, pilot_service as pilot
from agentic_task.postgres import PostgresStore
from agentic_task.remote import BearerCredential, RemoteAPIError, RemoteCoordinationBackend
from agentic_task.service import CoordinationASGIApp
from tests.test_delivery import ASGITransport
from tests.test_postgres_integration import _authorize

ROOT = Path(__file__).parents[1]
PROJECT = pilot.EXPECTED_PROJECT_ID
ORG = pilot.EXPECTED_ORGANIZATION_ID
KEY = b"credential-fencing-test-only-key-32-bytes"


def test_rotation_preserves_subsecond_expiry_boundary() -> None:
    expiry = datetime(2026, 9, 10, tzinfo=timezone.utc).timestamp() + 0.8
    sessions = {
        "old": {
            "status": "active",
            "expires_at": datetime.fromtimestamp(expiry, timezone.utc).isoformat(),
        }
    }
    with pytest.raises(provisioner.ProvisioningError, match="stopped or expired"):
        provisioner._require_prior_session_stopped(sessions, "old", now_epoch=expiry - 0.1)
    provisioner._require_prior_session_stopped(sessions, "old", now_epoch=expiry)


@pytest.fixture
def production(tmp_path: Path) -> Any:
    if not os.environ.get("AGENTIC_TEST_POSTGRES_DSN"):
        pytest.skip("AGENTIC_TEST_POSTGRES_DSN not configured")
    import psycopg
    from psycopg import sql

    admin_dsn = os.environ["AGENTIC_TEST_POSTGRES_DSN"]
    database = "agentic_fencing_" + uuid.uuid4().hex
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    dsn = urlsplit(admin_dsn)._replace(path="/" + database).geturl()
    try:
        store = PostgresStore(dsn)
        store.apply_migrations(ROOT / "migrations")
        manifest = provisioner.load_manifest(ROOT / "deploy/provisioning.example.json")

        def materialize(value: Any) -> Any:
            if isinstance(value, str) and value.startswith("replace-"):
                return "fencing-" + value.removeprefix("replace-")
            if isinstance(value, list):
                return [materialize(v) for v in value]
            if isinstance(value, dict):
                return {k: materialize(v) for k, v in value.items()}
            return value

        manifest = materialize(manifest)
        operator = Ed25519PrivateKey.generate()
        for device in manifest["devices"]:
            private = (
                operator
                if device["human_principal_id"] == "human:tobias"
                else Ed25519PrivateKey.generate()
            )
            public = private.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            device["ed25519_public_key"] = "ed25519:" + base64.b64encode(public).decode()
            device["public_key_fingerprint"] = "sha256:" + hashlib.sha256(public).hexdigest()

        def authorization(operation: str) -> Any:
            return _authorize(
                provisioner,
                manifest,
                operator,
                operation=operation,
                now_epoch=int(time.time()),
                nonce="fencing-" + uuid.uuid4().hex,
            )

        catalog_json, tokens = provisioner.provision(
            store,
            manifest,
            KEY,
            authorization("pilot.identity.provision"),
            ttl_seconds=300,
            now_epoch=int(time.time()),
        )
        catalog_path = tmp_path / "catalog.json"
        catalog_path.write_text(json.dumps(catalog_json))
        catalog = pilot.load_worker_catalog(
            catalog_path, canonical_remote=manifest["repository"]["canonical_remote"]
        )
        catalog = pilot.require_provisioned_catalog(store, catalog)
        # Isolated test database only; live activation requires protected policy.
        with store.transaction() as cursor:
            cursor.execute("UPDATE repositories SET enabled=true WHERE project_id=%s", (PROJECT,))
        authority = PostgresCredentialAuthority(store, PROJECT)
        factory = pilot.GovernanceBackendFactory(
            catalog,
            KEY,
            canonical_remote=manifest["repository"]["canonical_remote"],
            active_binding_signing_key=KEY,
            watcher_credential_current=authority.actor_is_current,
        )
        backend = pilot.PostgresSnapshotBackend(
            store, PROJECT, factory, credential_authority=authority
        )
        verifier = CredentialVerifier(KEY, is_current=authority.is_current)
        binding = {
            "organization_id": ORG,
            "project_id": PROJECT,
            "canonical_remote": manifest["repository"]["canonical_remote"],
            "git_host_repository_id": "1000000001",
            "service_identity": "test-service",
            "target_branch": "main",
            "policy_version": "1",
            "policy_commit": "a" * 40,
            "policy_hash": "b" * 64,
        }
        app = CoordinationASGIApp(
            backend,
            verifier,
            organization_id=ORG,
            project_id=PROJECT,
            policy_binding=binding,
            policy_evidence_resolver=lambda: {
                **binding,
                "active": True,
                "protected_branch_verified": True,
                "registration_matches": True,
                "verified_at": int(time.time()),
                "expires_at": int(time.time()) + 300,
            },
        )

        def remote(token: str) -> RemoteCoordinationBackend:
            return RemoteCoordinationBackend(
                "https://coordination.example",
                lambda: BearerCredential(token, time.time() + 300),
                transport=ASGITransport(app),
            )

        principal = next(p for p in manifest["principals"] if p["runtime"] == "codex")
        token = tokens[principal["credential_id"]]
        clone = next(c for c in manifest["clones"] if c["clone_id"] == principal["clone_id"])
        start = {
            "clone_id": principal["clone_id"],
            "worktree_id": clone["worktree_id"],
            "runtime": principal["runtime"],
            "model": principal["model"],
            "roles": principal["roles"],
        }

        def rotate() -> Any:
            return provisioner.rotate_credentials(
                store, manifest, KEY, authorization("pilot.credentials.rotate"), ttl_seconds=600
            )

        yield SimpleNamespace(
            store=store,
            manifest=manifest,
            principal=principal,
            tokens=tokens,
            token=token,
            remote=remote,
            old=remote(token),
            start=start,
            rotate=rotate,
            authority=authority,
            backend=backend,
            factory=factory,
            verifier=verifier,
            authorization=authorization,
        )
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


def claims(token: str) -> Any:
    return CredentialVerifier(KEY).verify(token, organization_id=ORG, project_id=PROJECT)


def assert_fenced(p: Any) -> None:
    snapshot = p.store.latest_snapshot(PROJECT)
    operations = [
        ("start_session", p.start),
        ("heartbeat", {}),
        ("read_deliveries", {}),
        (
            "acknowledge_delivery",
            {"delivery_id": "old-message", "delivery_signature": "old-signature"},
        ),
    ]
    for operation, body in operations:
        with pytest.raises(RemoteAPIError) as error:
            getattr(p.old, operation)(body)
        assert error.value.code == "authentication_failed", (operation, error.value.code)
    assert p.store.latest_snapshot(PROJECT) == snapshot
    assert not p.authority.is_current(claims(p.token))


def test_rotation_before_first_start_fences_old_token(production: Any) -> None:
    p = production
    assert p.authority.is_current(claims(p.token))
    assert p.store.latest_snapshot(PROJECT) is None
    rotated = p.rotate()[p.principal["credential_id"]]
    assert_fenced(p)
    current = p.remote(rotated)
    assert current.start_session(p.start)["ok"]
    assert current.heartbeat({})["ok"]
    assert current.read_deliveries({})["ok"]
    live = p.backend.capabilities()["features"]["live_watcher_sessions"]
    assert [item["session_id"] for item in live] == [claims(rotated).session_id]


@pytest.mark.parametrize("ended", ["stopped", "expired"])
def test_rotation_after_session_end_fences_old_poll_and_proof(production: Any, ended: str) -> None:
    p = production
    assert p.old.start_session(p.start)["ok"]
    assert p.old.read_deliveries({})["ok"]
    assert p.backend.capabilities()["features"]["live_watcher_sessions"]
    if ended == "stopped":
        assert p.old.stop_session({})["ok"]
    else:

        def expire(state: Any) -> Any:
            state["backend"]["coordination"]["sessions"][claims(p.token).session_id][
                "expires_at"
            ] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            return state, None

        p.store.mutate_snapshot(PROJECT, expire)
    rotated = p.rotate()[p.principal["credential_id"]]
    assert_fenced(p)
    assert p.backend.capabilities()["features"]["live_watcher_sessions"] == []
    assert p.remote(rotated).start_session(p.start)["ok"]
    assert p.remote(rotated).read_deliveries({})["ok"]
    assert [
        r["session_id"] for r in p.backend.capabilities()["features"]["live_watcher_sessions"]
    ] == [claims(rotated).session_id]


def test_rotation_rollback_preserves_prior_authority(production: Any, monkeypatch: Any) -> None:
    p = production
    original = provisioner._rotated_session_id
    count = 0

    def fail_late(*args: Any) -> Any:
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError("injected rotation rollback")
        return original(*args)

    auth = p.authorization("pilot.credentials.rotate")
    with monkeypatch.context() as patch:
        patch.setattr(provisioner, "_rotated_session_id", fail_late)
        with pytest.raises(RuntimeError, match="injected rotation rollback"):
            provisioner.rotate_credentials(p.store, p.manifest, KEY, auth, ttl_seconds=600)
    assert all(p.authority.is_current(claims(t)) for t in p.tokens.values())
    # The rolled-back authorization nonce can be used again.
    rotated = provisioner.rotate_credentials(p.store, p.manifest, KEY, auth, ttl_seconds=600)
    assert all(p.authority.is_current(claims(t)) for t in rotated.values())


@pytest.mark.parametrize("operation", ["start_session", "heartbeat"])
def test_request_authenticated_before_rotation_is_rechecked_inside_lock(
    production: Any, monkeypatch: Any, operation: str
) -> None:
    p = production
    if operation == "heartbeat":
        assert p.old.start_session(p.start)["ok"]
    reached, release = threading.Event(), threading.Event()
    original = p.store.mutate_snapshot

    def pause(*args: Any, **kwargs: Any) -> Any:
        if threading.current_thread().name.startswith("stale-request"):
            reached.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(p.store, "mutate_snapshot", pause)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="stale-request") as pool:
        future = pool.submit(
            getattr(p.old, operation), p.start if operation == "start_session" else {}
        )
        try:
            assert reached.wait(5)
            if operation == "heartbeat":
                assert p.old.stop_session({})["ok"]
            p.rotate()
            before = p.store.latest_snapshot(PROJECT)
        finally:
            release.set()
        with pytest.raises(RemoteAPIError) as error:
            future.result(timeout=5)
        assert error.value.code == "authentication_failed"
    assert p.store.latest_snapshot(PROJECT) == before


@pytest.mark.parametrize("operation", ["start_session", "heartbeat"])
def test_rotation_waits_for_coordination_then_rejects_live_predecessor(
    production: Any, monkeypatch: Any, operation: str
) -> None:
    p = production
    if operation == "heartbeat":
        assert p.old.start_session(p.start)["ok"]
    reached, release = threading.Event(), threading.Event()
    original = p.authority.require_current

    def pause(*args: Any) -> None:
        original(*args)
        reached.set()
        assert release.wait(5)

    monkeypatch.setattr(p.authority, "require_current", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        operation_future = pool.submit(
            getattr(p.old, operation), p.start if operation == "start_session" else {}
        )
        try:
            assert reached.wait(5)
            rotation_future = pool.submit(p.rotate)
            deadline = time.monotonic() + 3
            blocked = False
            while time.monotonic() < deadline:
                with p.store.transaction() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event='advisory'"
                    )
                    blocked = cursor.fetchone()[0] > 0
                if blocked or rotation_future.done():
                    break
                time.sleep(0.01)
            assert blocked, "rotation did not wait on the coordination project lock"
        finally:
            release.set()
        assert operation_future.result(timeout=5)["ok"]
        with pytest.raises(provisioner.ProvisioningError, match="stopped or expired"):
            rotation_future.result(timeout=5)
    assert p.authority.is_current(claims(p.token))


@pytest.mark.parametrize("child_ttl", [200, 900])
def test_assignment_credential_requires_current_parent(production: Any, child_ttl: int) -> None:
    p = production
    reviewer = next(
        principal for principal in p.manifest["principals"] if "correctness" in principal["roles"]
    )
    parent = claims(p.tokens[reviewer["credential_id"]])
    role = "correctness"
    now = datetime.now(timezone.utc)
    assignment = SimpleNamespace(
        assignment_id="assignment-1",
        submission_id="submission-1",
        role=Role(role),
        expires_at=now + timedelta(seconds=child_ttl),
    )
    principal = p.factory.catalog.principals[parent.agent_principal_id]
    identity = AgentIdentity(
        principal_id=parent.agent_principal_id,
        delegation_root_id=parent.delegation_root_id,
        delegation_lineage=(),
        device_id=principal.device_id,
        runtime=principal.runtime,
        model=principal.model,
        model_family=principal.model_family,
        session_id=parent.session_id,
        credential_id=parent.credential_id,
    )
    issued = pilot.assignment_credential_issuer(KEY, p.factory.catalog)(assignment, identity, now)
    child = claims(issued.token)
    expires = child.expires_at
    assert (expires > parent.expires_at) == (child_ttl == 900)
    record = {
        "parent_credential_id": parent.credential_id,
        "agent_principal_id": parent.agent_principal_id,
        "delegation_root_id": parent.delegation_root_id,
        "session_id": parent.session_id,
        "role": role,
        "assignment_id": child.assignment_id,
        "submission_id": child.submission_id,
        "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
        "revoked_at": None,
    }
    state = p.backend._dump(p.factory.create())
    state["backend"]["assignment_credentials"][child.credential_id] = record
    p.store.mutate_snapshot(PROJECT, lambda _: (state, None))
    assert p.authority.is_current(child)
    assert p.verifier.verify(issued.token, organization_id=ORG, project_id=PROJECT) == child
    for changed in [
        replace(child, session_id="wrong"),
        replace(child, human_principal_id="human:colleague_b"),
        replace(child, assignment_id="other"),
        replace(child, roles=("nonexistent",)),
    ]:
        assert not p.authority.is_current(changed)
    p.rotate()
    assert not p.authority.is_current(child)
    with p.store.transaction() as cursor, pytest.raises(CredentialError, match="no longer current"):
        p.authority.require_current(cursor, p.store.latest_snapshot(PROJECT), child)


def test_old_live_snapshot_cannot_restore_watcher_authority(production: Any) -> None:
    p = production
    assert p.old.start_session(p.start)["ok"]
    assert p.old.read_deliveries({})["ok"]
    old_live = p.store.latest_snapshot(PROJECT)
    assert p.backend.capabilities()["features"]["live_watcher_sessions"]
    assert p.old.stop_session({})["ok"]
    p.rotate()
    # Model a persisted legacy race: old heartbeat committed after rotation.
    old_live["backend"]["coordination"]["sessions"][claims(p.token).session_id]["expires_at"] = (
        datetime.now(timezone.utc) + timedelta(seconds=300)
    ).isoformat()
    p.store.mutate_snapshot(PROJECT, lambda _: (old_live, None))
    assert p.backend.capabilities()["features"]["live_watcher_sessions"] == []
    assert_fenced(p)


@pytest.mark.parametrize(
    "field,value",
    [
        ("organization_id", "another-org"),
        ("project_id", "another-project"),
        ("human_principal_id", "another-human"),
        ("agent_principal_id", "another-agent"),
        ("delegation_root_id", "another-root"),
        ("session_id", "another-session"),
        ("credential_id", "another-credential"),
        ("roles", ("security",)),
    ],
)
def test_root_scope_cannot_be_substituted(production: Any, field: str, value: Any) -> None:
    p = production
    assert p.authority.is_current(claims(p.token))
    assert not p.authority.is_current(replace(claims(p.token), **{field: value}))


@pytest.mark.parametrize("change", ["credential", "device", "human", "agent", "session", "scope"])
def test_disabled_or_unbound_parent_is_denied(production: Any, change: str) -> None:
    p = production
    statements = {
        "credential": (
            "UPDATE credentials SET revoked_at=clock_timestamp() WHERE id=%s",
            p.principal["credential_id"],
        ),
        "device": (
            "UPDATE devices SET revoked_at=clock_timestamp() WHERE id=%s",
            p.principal["device_id"],
        ),
        "human": (
            "UPDATE human_principals SET disabled_at=clock_timestamp() WHERE id=%s",
            p.principal["human_principal_id"],
        ),
        "agent": (
            "UPDATE agent_principals SET enabled=false WHERE id=%s",
            p.principal["agent_principal_id"],
        ),
        "session": (
            "UPDATE sessions SET stopped_at=clock_timestamp() WHERE id=%s",
            p.principal["session_id"],
        ),
        "scope": (
            "UPDATE credentials SET scope_hash=repeat('0',64) WHERE id=%s",
            p.principal["credential_id"],
        ),
    }
    query, identity = statements[change]
    with p.store.transaction() as cursor:
        cursor.execute(query, (identity,))
    assert_fenced(p)


def test_authenticated_transport_preserves_idempotent_replay(production: Any) -> None:
    p = production
    assert p.old.start_session(p.start)["ok"]
    request = {"request_id": "heartbeat-retry", "idempotency_key": "heartbeat-retry"}
    first = p.old.heartbeat(request)
    before = p.store.latest_snapshot(PROJECT)
    current = claims(p.token)
    shorter_token = CredentialIssuer(KEY, clock=lambda: current.issued_at).issue(
        organization_id=current.organization_id,
        project_id=current.project_id,
        human_principal_id=current.human_principal_id,
        agent_principal_id=current.agent_principal_id,
        delegation_root_id=current.delegation_root_id,
        session_id=current.session_id,
        credential_id=current.credential_id,
        roles=current.roles,
        ttl_seconds=200,
    )
    assert p.remote(shorter_token).heartbeat(request) == first
    assert p.store.latest_snapshot(PROJECT) == before


def test_production_backend_rejects_missing_authenticated_claims(production: Any) -> None:
    p = production
    with pytest.raises(CredentialError, match="authenticated credentials required"):
        p.backend.start_session(p.start)
    assert p.store.latest_snapshot(PROJECT) is None
