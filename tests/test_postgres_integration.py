from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import os
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agentic_task.auth import CredentialVerifier
from agentic_task.postgres import PostgresStore


DSN = os.environ.get("AGENTIC_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_POSTGRES_DSN not configured")


def _authorize(
    provisioner: object,
    manifest: dict[str, object],
    private_key: Ed25519PrivateKey,
    *,
    operation: str,
    now_epoch: int,
    nonce: str,
) -> object:
    operator_device = next(
        device for device in manifest["devices"] if device["human_principal_id"] == "human:tobias"
    )
    payload = {
        "schema_version": "1.0",
        "project_id": "example-consumer-pilot",
        "operation": operation,
        "manifest_sha256": provisioner._canonical_hash(manifest),
        "human_principal_id": "human:tobias",
        "device_id": operator_device["device_id"],
        "issued_at": now_epoch,
        "expires_at": now_epoch + 300,
        "nonce": nonce,
    }
    signature = private_key.sign(
        b"multi-agentic-operator-authorization-v1\0" + provisioner._canonical_bytes(payload)
    )
    artifact = {
        **payload,
        "signature": "ed25519:" + base64.b64encode(signature).decode("ascii"),
    }
    return provisioner.verify_operator_authorization(
        artifact,
        manifest,
        operation=operation,
        now_epoch=now_epoch + 1,
    )


def test_real_postgres_migration_and_immutability() -> None:
    assert DSN is not None
    store = PostgresStore(DSN)
    root = Path(__file__).parents[1]
    assert store.apply_migrations(root / "migrations") == [1, 2, 3, 4, 5, 6, 7, 8]
    assert store.apply_migrations(root / "migrations") == []

    with store.transaction() as cursor:
        cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        tables = {row[0] for row in cursor.fetchall()}
        assert {"repositories", "claims", "review_attestations", "audit_events"} <= tables
        cursor.execute("INSERT INTO organizations(id, name) VALUES ('org-test', 'Pilot test')")
        cursor.execute(
            "INSERT INTO repositories(project_id, organization_id, canonical_remote, "
            "service_identity, target_branch, enabled) VALUES (%s,%s,%s,%s,%s,true)",
            (
                "postgres-integration-test",
                "org-test",
                "https://github.com/example/postgres-integration-test",
                "github-app:postgres-integration-test",
                "main",
            ),
        )
        cursor.execute(
            "SELECT has_table_privilege('agentic_runtime','coordination_snapshots','SELECT'),"
            "has_table_privilege('agentic_runtime','coordination_snapshots','INSERT'),"
            "has_table_privilege('agentic_runtime','audit_events','UPDATE')"
        )
        assert cursor.fetchone() == (True, True, False)
        cursor.execute(
            "INSERT INTO audit_events(event_id, organization_id, project_id, event_type, "
            "object_type, data) VALUES ('event-1','org-test','postgres-integration-test',"
            "'test','repository','{}'::jsonb)"
        )

    result = store.mutate_snapshot(
        "postgres-integration-test", lambda previous: ({"counter": 1}, "created")
    )
    assert result == "created"
    assert store.latest_snapshot("postgres-integration-test") == {"counter": 1}
    second_process_store = PostgresStore(DSN)
    second_process_store.mutate_snapshot(
        "postgres-integration-test", lambda previous: (previous or {}, "replayed")
    )
    with store.transaction() as cursor:
        cursor.execute(
            "SELECT count(*) FROM coordination_snapshots WHERE project_id = %s",
            ("postgres-integration-test",),
        )
        assert cursor.fetchone()[0] == 1

    with pytest.raises(Exception), store.transaction() as cursor:
        cursor.execute("UPDATE audit_events SET event_type='tampered' WHERE event_id='event-1'")


def test_real_postgres_constitutional_provisioning_is_idempotent(
    tmp_path: Path,
) -> None:
    assert DSN is not None
    _exercise_constitutional_provisioning(PostgresStore(DSN), tmp_path)


def _exercise_constitutional_provisioning(store, tmp_path, *, migration_checkpoint=None):
    root = Path(__file__).parents[1]
    # The script became a thin shim; the provisioning API lives in the package.
    import agentic_task.pilot_provisioning as provisioner

    store.apply_migrations(root / "migrations")
    manifest = provisioner.load_manifest(root / "deploy" / "provisioning.example.json")

    def materialize(value: object) -> object:
        if isinstance(value, str) and value.startswith("replace-"):
            return "integration-" + value.removeprefix("replace-")
        if isinstance(value, list):
            return [materialize(item) for item in value]
        if isinstance(value, dict):
            return {key: materialize(item) for key, item in value.items()}
        return value

    manifest = materialize(manifest)
    assert isinstance(manifest, dict)
    operator_key = Ed25519PrivateKey.generate()
    operator_public_key = operator_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    for device in manifest["devices"]:
        public_key = operator_public_key
        if device["human_principal_id"] != "human:tobias":
            public_key = (
                Ed25519PrivateKey.generate()
                .public_key()
                .public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
            )
        device["ed25519_public_key"] = "ed25519:" + base64.b64encode(public_key).decode("ascii")
        device["public_key_fingerprint"] = "sha256:" + hashlib.sha256(public_key).hexdigest()
    key = b"real-postgres-test-signing-key-at-least-32-bytes"
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    first_authorization = _authorize(
        provisioner,
        manifest,
        operator_key,
        operation="pilot.identity.provision",
        now_epoch=now_epoch,
        nonce="first-provision-authorization-nonce",
    )
    first_catalog, first_tokens = provisioner.provision(
        store,
        manifest,
        key,
        first_authorization,
        ttl_seconds=300,
        now_epoch=now_epoch,
    )
    second_authorization = _authorize(
        provisioner,
        manifest,
        operator_key,
        operation="pilot.identity.provision",
        now_epoch=now_epoch,
        nonce="second-provision-authorization-nonce",
    )
    second_catalog, second_tokens = provisioner.provision(
        store,
        manifest,
        key,
        second_authorization,
        ttl_seconds=300,
        now_epoch=now_epoch + 1,
    )
    assert second_catalog == first_catalog
    assert second_tokens == first_tokens
    assert len(first_tokens) == 8
    rotation_authorization = _authorize(
        provisioner,
        manifest,
        operator_key,
        operation="pilot.credentials.rotate",
        now_epoch=now_epoch,
        nonce="first-credential-rotation-nonce",
    )
    rotated_tokens = provisioner.rotate_credentials(
        store,
        manifest,
        key,
        rotation_authorization,
        ttl_seconds=600,
    )
    assert set(rotated_tokens) == set(first_tokens)
    assert rotated_tokens != first_tokens
    first_principal = next(
        principal
        for principal in manifest["principals"]
        if principal["credential_id"] == sorted(rotated_tokens)[0]
    )
    rotated_claims = CredentialVerifier(key).verify(
        rotated_tokens[first_principal["credential_id"]],
        organization_id="example-consumer-pilot-org",
        project_id="example-consumer-pilot",
    )
    assert rotated_claims.credential_id == first_principal["credential_id"]
    assert rotated_claims.session_id != first_principal["session_id"]
    with store.transaction() as cursor:
        cursor.execute(
            "SELECT c.token_session_id,new_session.stopped_at,old_session.stopped_at "
            "FROM credentials c JOIN sessions new_session ON new_session.id=c.token_session_id "
            "JOIN sessions old_session ON old_session.id=%s WHERE c.id=%s",
            (first_principal["session_id"], first_principal["credential_id"]),
        )
        session_binding = cursor.fetchone()
    assert session_binding is not None
    assert session_binding[0] == rotated_claims.session_id
    assert session_binding[1] is None
    assert session_binding[2] is not None
    with pytest.raises(provisioner.ProvisioningError, match="already consumed"):
        provisioner.rotate_credentials(
            store,
            manifest,
            key,
            rotation_authorization,
            ttl_seconds=601,
        )
    token_directory = tmp_path / "rotated-tokens"
    provisioner.write_rotated_tokens(rotated_tokens, token_directory)
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in token_directory.iterdir())
    credential_id = sorted(first_tokens)[0]
    assert store.credential_revoked(credential_id) is False
    with store.transaction() as cursor:
        cursor.execute(
            "UPDATE credentials SET revoked_at=clock_timestamp() WHERE id=%s",
            (credential_id,),
        )
    assert store.credential_revoked(credential_id) is True

    # deploy/verify_protected_policy.py is a refusal stub; the signing API
    # lives in the package module behind the verified launcher.
    import agentic_task.policy_verifier as verifier

    policy = {
        "schema_version": "1.0",
        "project_id": "example-consumer-pilot",
        "service_identity": "github-app:example-consumer-governance",
        "policy_version": "2026-08-21.test",
        "repository": {
            "canonical_remote": "https://github.com/ApprovedPilotOwner/example-consumer.git",
            "git_host_repository_id": "1000000001",
        },
        "target_branches": ["main"],
        "risk_tiers": {
            "ordinary": {
                "default": True,
                "required_checks": ["lint", "project-build", "project-check"],
            },
            "security_governance": {
                "paths": [".agents/**"],
                "required_checks": ["lint", "project-build", "project-check"],
                "minimum_model_families": 2,
            },
        },
        "required_roles": {
            "ordinary": {"correctness": 1, "integration": 1},
            "security_governance": {
                "correctness": 1,
                "security": 1,
                "integration": 1,
            },
        },
        "worker_attestation": {
            "producer_id": "pilot-isolated-runner-v1",
            "image_digest": f"sha256:{'1' * 64}",
            "command_sha256": "2" * 64,
        },
        "model_usage": {
            "profiles": {
                model: {
                    "provider": "openai" if model == "gpt-5" else "anthropic",
                    "model": model,
                    "per_call": {
                        "max_input_tokens": 1000,
                        "max_output_tokens": 500,
                        "max_total_tokens": 1500,
                        "max_cost_microusd": 10,
                    },
                    "per_assignment": {
                        "max_input_tokens": 3000,
                        "max_output_tokens": 1500,
                        "max_total_tokens": 4500,
                        "max_cost_microusd": 30,
                    },
                    "cost_rates": {
                        "input_microusd_per_million_tokens": 1000,
                        "output_microusd_per_million_tokens": 2000,
                    },
                }
                for model in ("gpt-5", "claude-opus")
            },
        },
        "model_families": {
            "gpt-5": "openai-gpt-5",
            "claude-opus": "anthropic-claude",
        },
        "protected_policy_paths": [".agents/agent-governance.json"],
    }
    policy_key = b"real-postgres-policy-evidence-key-at-least-32-bytes"
    commit = "a" * 40
    payload = {
        "schema_version": "1.0",
        "organization_id": "example-consumer-pilot-org",
        "project_id": "example-consumer-pilot",
        "canonical_remote": "https://github.com/ApprovedPilotOwner/example-consumer.git",
        "git_host_repository_id": "1000000001",
        "target_branch": "main",
        "policy_commit": commit,
        "policy": policy,
        "verified_at": now_epoch,
        "expires_at": now_epoch + 300,
        "verification": {
            "source": "authenticated-github-api",
            "repository_full_name": "ApprovedPilotOwner/example-consumer",
            "repository_private": True,
            "repository_owner_type": "Organization",
            "organization_owned": True,
            "default_branch": "main",
            "branch_protected": True,
            "branch_protection_hash": "b" * 64,
            "protection": {
                "strict_app_bound_status_checks": True,
                "pull_request_review_gate_absent": True,
                "integration_app_only": True,
                "admins_enforced": True,
                "force_pushes_blocked": True,
                "deletions_blocked": True,
            },
            "required_check_apps": {"lint": 15368, "project-build": 15368, "project-check": 15368},
            "integration_app_id": 4242,
            "integration_app_slug": "example-consumer-governance",
            "policy_blob_sha": "c" * 40,
        },
    }
    bundle = {**payload, "signature": verifier.sign_bundle(payload, policy_key)}
    bundle_path = tmp_path / "protected-policy-bundle.json"
    bundle_path.write_text(json.dumps(bundle))
    rebound_manifest = json.loads(json.dumps(manifest))
    rebound_manifest["repository"]["canonical_remote"] = payload["canonical_remote"]
    rebound_catalog = provisioner.rebind_repository(
        store,
        rebound_manifest,
        _authorize(
            provisioner,
            rebound_manifest,
            operator_key,
            operation="pilot.repository.rebind",
            now_epoch=now_epoch,
            nonce="first-repository-rebind-nonce",
        ),
        bundle_path=bundle_path,
        policy_evidence_key=policy_key,
        integration_app_id=4242,
    )
    manifest = rebound_manifest
    registration = store.registered_repository("example-consumer-pilot")
    assert registration is not None
    assert registration["canonical_remote"] == payload["canonical_remote"]
    assert all(
        clone["canonical_remote"] == payload["canonical_remote"]
        for clone in rebound_catalog["clones"]
    )
    if migration_checkpoint is not None:
        migration_checkpoint("disabled_rebound")
    activated = provisioner.activate_registration(
        store,
        authorization=_authorize(
            provisioner,
            manifest,
            operator_key,
            operation="pilot.policy.activate",
            now_epoch=now_epoch,
            nonce="first-activation-authorization-nonce",
        ),
        manifest_hash=provisioner._canonical_hash(manifest),
        bundle_path=bundle_path,
        policy_evidence_key=policy_key,
        integration_app_id=4242,
    )
    assert activated["policy_commit"] == commit
    assert store.registered_repository("example-consumer-pilot")["enabled"] is True
    if migration_checkpoint is not None:
        migration_checkpoint("active_rebound")
    refreshed_payload = {
        **payload,
        "expires_at": now_epoch + 299,
    }
    refreshed_bundle = {
        **refreshed_payload,
        "signature": verifier.sign_bundle(refreshed_payload, policy_key),
    }
    bundle_path.write_text(json.dumps(refreshed_bundle))
    assert (
        provisioner.activate_registration(
            store,
            authorization=_authorize(
                provisioner,
                manifest,
                operator_key,
                operation="pilot.policy.activate",
                now_epoch=now_epoch,
                nonce="second-activation-authorization-nonce",
            ),
            manifest_hash=provisioner._canonical_hash(manifest),
            bundle_path=bundle_path,
            policy_evidence_key=policy_key,
            integration_app_id=4242,
        )["active"]
        is True
    )
    with store.transaction() as cursor:
        cursor.execute(
            "SELECT count(*) FROM audit_events WHERE event_type='pilot.policy_activated'"
        )
        assert cursor.fetchone()[0] == 1
        cursor.execute(
            "SELECT count(*) FROM audit_events WHERE event_type='pilot.repository_rebound'"
        )
        assert cursor.fetchone()[0] == 1


@pytest.fixture
def isolated_deployment_store():
    """One owned disposable database per context test; never a live service DB."""
    import uuid
    import psycopg
    from psycopg import sql
    from urllib.parse import urlsplit

    assert DSN is not None
    name = "task0056_case_" + uuid.uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        store = PostgresStore(urlsplit(DSN)._replace(path="/" + name).geturl())
        store.apply_migrations(Path(__file__).parents[1] / "migrations")
        yield store
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def _database_bytes(store):
    """Snapshot every public table, including nonce/audit/principal rows."""
    from psycopg import sql
    tables = {}
    with store.transaction() as cursor:
        cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
        names = [row[0] for row in cursor.fetchall()]
        for name in names:
            cursor.execute(sql.SQL("SELECT row_to_json(t)::text FROM {} t ORDER BY row_to_json(t)::text").format(sql.Identifier(name)))
            tables[name] = [row[0] for row in cursor.fetchall()]
    return json.dumps(tables, sort_keys=True).encode()


def test_disabled_synthetic_registration_is_atomic_isolated_and_idempotent(isolated_deployment_store):
    from agentic_task import pilot_service as service
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    from test_deployment_profile import synthetic_business_app, registration_template
    store = isolated_deployment_store
    pilot = service.ensure_disabled_registration(store, registration_template(PILOT_BOOTSTRAP))
    context = synthetic_business_app()
    first = service.ensure_disabled_registration(store, registration_template(context), context=context)
    before = _database_bytes(store)
    assert service.ensure_disabled_registration(store, registration_template(context), context=context) == first
    assert _database_bytes(store) == before
    assert store.registered_repository(PILOT_BOOTSTRAP.project_id) == pilot
    assert first["enabled"] is False
    assert all(first[name] is None for name in ("active_policy_commit", "active_policy_hash", "policy_version"))
    with store.transaction() as cursor:
        for table in ("human_principals", "devices", "repository_clones", "agent_principals", "credentials", "sessions", "operator_authorizations", "audit_events"):
            cursor.execute(f"SELECT count(*) FROM {table}")
            assert cursor.fetchone() == (0,)


@pytest.mark.parametrize("field,value", [
    ("enabled", True), ("active_policy_commit", "a" * 40), ("active_policy_hash", "b" * 64),
    ("policy_version", "synthetic-policy"), ("emergency_stopped_at", "2026-01-01T00:00:00Z"),
    ("canonical_remote", "https://github.com/OtherPerson/synthetic-business-app.git"),
    ("git_host_repository_id", "900000000002"), ("service_identity", "github-app:other"),
    ("target_branch", "another-main"),
])
def test_disabled_registration_refusal_preserves_all_rows(isolated_deployment_store, field, value):
    from psycopg import sql
    from agentic_task import pilot_service as service
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    from test_deployment_profile import synthetic_business_app, registration_template
    store = isolated_deployment_store
    context = synthetic_business_app()
    service.ensure_disabled_registration(store, registration_template(PILOT_BOOTSTRAP))
    service.ensure_disabled_registration(store, registration_template(context), context=context)
    with store.transaction() as cursor:
        cursor.execute(sql.SQL("UPDATE repositories SET {}=%s WHERE project_id=%s").format(sql.Identifier(field)), (value, context.project_id))
    before = _database_bytes(store)
    with pytest.raises(service.ConfigurationError):
        service.ensure_disabled_registration(store, registration_template(context), context=context)
    assert _database_bytes(store) == before


@pytest.mark.parametrize("provision_pilot", [False, True])
def test_repository_identity_serializes_both_inserters_across_projects(isolated_deployment_store, provision_pilot):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Barrier
    from agentic_task import pilot_service as service, pilot_provisioning as provisioner
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    from test_deployment_profile import synthetic_business_app, registration_template
    from test_provision_pilot_identity import _operator_manifest

    store = isolated_deployment_store
    first = PILOT_BOOTSTRAP if provision_pilot else synthetic_business_app()
    second = replace(first, project_id="synthetic-alias-project", organization_id="synthetic-alias-domain")
    barrier = Barrier(2)
    key = Ed25519PrivateKey.generate()
    manifest = _operator_manifest(key)
    epoch = int(datetime.now(timezone.utc).timestamp())
    authorization = _authorize(provisioner, manifest, key, operation="pilot.identity.provision",
                             now_epoch=epoch, nonce="concurrent-pilot-provision-nonce")

    def register(context):
        barrier.wait(timeout=10)
        try:
            if provision_pilot and context == first:
                provisioner.provision(store, manifest, b"s" * 32, authorization,
                                      ttl_seconds=300, now_epoch=epoch, context=context)
            else:
                service.ensure_disabled_registration(store, registration_template(context), context=context)
            return context.project_id, "ok"
        except (service.ConfigurationError, provisioner.ProvisioningError) as exc:
            assert "already registered to another project" in str(exc)
            return context.project_id, "refused"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(register, (first, second)))
    assert sorted(status for _, status in outcomes) == ["ok", "refused"]
    winner = next(project for project, status in outcomes if status == "ok")
    with store.transaction() as cursor:
        cursor.execute("SELECT project_id FROM repositories WHERE git_host_repository_id=%s", (first.git_host_repository_id,))
        assert cursor.fetchall() == [(winner,)]
        cursor.execute("SELECT id FROM organizations ORDER BY id")
        assert cursor.fetchall() == [(first.organization_id if winner == first.project_id else second.organization_id,)]
        cursor.execute("SELECT count(*) FROM operator_authorizations")
        assert cursor.fetchone() == ((1 if provision_pilot and winner == first.project_id else 0),)
    # Repeating the refused insertion preserves every winner row byte-for-byte.
    before = _database_bytes(store)
    loser = second if winner == first.project_id else first
    with pytest.raises(service.ConfigurationError, match="already registered"):
        service.ensure_disabled_registration(store, registration_template(loser), context=loser)
    assert _database_bytes(store) == before


def test_authorization_consumers_preserve_rows_on_cross_binding(isolated_deployment_store):
    from dataclasses import replace
    from agentic_task import pilot_provisioning as provisioner
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    from test_provision_pilot_identity import _operator_manifest
    store = isolated_deployment_store
    key = Ed25519PrivateKey.generate()
    manifest = _operator_manifest(key)
    now = int(datetime.now(timezone.utc).timestamp())
    good = _authorize(provisioner, manifest, key, operation="pilot.identity.provision",
                      now_epoch=now, nonce="preservation-initial-provision-nonce")
    provisioner.provision(store, manifest, b"s" * 32, good, ttl_seconds=300, now_epoch=now)
    before = _database_bytes(store)
    for operation in ("pilot.identity.provision", "pilot.credentials.rotate", "pilot.policy.activate", "pilot.repository.rebind"):
        good = _authorize(provisioner, manifest, key, operation=operation,
                          now_epoch=now, nonce="preservation-substitution-" + operation.replace(".", "-"))
        for field, value in (("project_id", "other-project"), ("manifest_identity", ("other",) * 6),
                             ("manifest_hash", "f" * 64), ("operation", "pilot.other")):
            wrong = replace(good, **{field: value})
            kwargs = dict(bundle_path=Path("/unused"), policy_evidence_key=b"p" * 32,
                          integration_app_id=4242, context=PILOT_BOOTSTRAP)
            with pytest.raises(provisioner.ProvisioningError):
                if operation == "pilot.identity.provision":
                    provisioner.provision(store, manifest, b"s" * 32, wrong, ttl_seconds=300, now_epoch=now)
                elif operation == "pilot.credentials.rotate":
                    provisioner.rotate_credentials(store, manifest, b"s" * 32, wrong, ttl_seconds=300)
                elif operation == "pilot.policy.activate":
                    provisioner.activate_registration(store, authorization=wrong, manifest_hash=provisioner._canonical_hash(manifest), **kwargs)
                else:
                    provisioner.rebind_repository(store, manifest, wrong, **kwargs)
            assert _database_bytes(store) == before


@pytest.mark.parametrize("provision_pilot", [False, True])
def test_both_inserters_wait_on_immutable_repository_lock(isolated_deployment_store, provision_pilot):
    """An externally held repository lock must block either insertion path."""
    from concurrent.futures import ThreadPoolExecutor
    import time
    from agentic_task import pilot_service as service, pilot_provisioning as provisioner
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    from test_deployment_profile import synthetic_business_app, registration_template
    from test_provision_pilot_identity import _operator_manifest
    store = isolated_deployment_store
    context = PILOT_BOOTSTRAP if provision_pilot else synthetic_business_app()
    key = Ed25519PrivateKey.generate()
    manifest = _operator_manifest(key)
    epoch = int(datetime.now(timezone.utc).timestamp())
    authorization = _authorize(provisioner, manifest, key, operation="pilot.identity.provision",
                              now_epoch=epoch, nonce="lock-order-provision-authorization-nonce")

    def insert():
        if provision_pilot:
            return provisioner.provision(store, manifest, b"s" * 32, authorization,
                                         ttl_seconds=300, now_epoch=epoch)
        return service.ensure_disabled_registration(store, registration_template(context), context=context)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with store.transaction() as holder:
            holder.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                           (f"repository:github.com:{context.git_host_repository_id}",))
            future = executor.submit(insert)
            deadline = time.monotonic() + 5
            blocked = False
            while time.monotonic() < deadline and not future.done():
                # Fresh transaction avoids a cached pg_stat_activity snapshot.
                with store.transaction() as cursor:
                    cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                                   "AND wait_event_type='Lock' AND wait_event='advisory'")
                    blocked = cursor.fetchone()[0] >= 1
                if blocked:
                    break
                time.sleep(0.01)
        # Release holder before executor shutdown even if the assertion fails.
        result = future.result(timeout=10)
    assert blocked, "inserter bypassed the shared immutable-repository lock"
    assert result


@pytest.mark.parametrize("state", ["active_original", "disabled_rebound", "active_rebound"])
def test_migrate_preserves_existing_pilot_binding(
    isolated_deployment_store, tmp_path, monkeypatch, state,
):
    """Redeployment preserves activated and constitutionally rebound bindings."""
    from urllib.parse import urlsplit
    import psycopg
    from agentic_task import pilot_service as service
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    from test_deployment_profile import registration_template

    store = isolated_deployment_store
    dsn = urlsplit(store._dsn)
    password = tmp_path / "synthetic-migrator-password"
    password.write_text(dsn.password)
    runtime_password = tmp_path / "synthetic-runtime-password"
    runtime_password.write_text("synthetic-runtime-password-at-least-32-bytes")
    registration_file = tmp_path / "registration.json"
    registration_file.write_text(json.dumps(registration_template(PILOT_BOOTSTRAP)))
    environment = {
        "AGENTIC_DB_USER": "agentic_migrator",
        "AGENTIC_DB_HOST": dsn.hostname,
        "AGENTIC_DB_PORT": str(dsn.port or 5432),
        "AGENTIC_DB_NAME": dsn.path.removeprefix("/"),
        "AGENTIC_DB_PASSWORD_FILE": str(password),
        "AGENTIC_DB_SSLMODE": "disable",
        "AGENTIC_RUNTIME_DB_PASSWORD_FILE": str(runtime_password),
        "AGENTIC_REGISTRATION_FILE": str(registration_file),
        "AGENTIC_MIGRATION_DIR": str(Path(__file__).parents[1] / "migrations"),
    }
    # Existing role DDL binds PASSWORD as a parameter. PostgreSQL requires
    # client-side binding for that SQL. Keep all migrate_database SQL real,
    # while isolating this regression from the pre-existing driver-DDL issue.
    # Map the reserved migration role to this disposable fixture's administrator.
    def migration_store(selected_dsn):
        assert urlsplit(selected_dsn).path == dsn.path
        return PostgresStore(store._dsn, connect=lambda value: psycopg.connect(
            value, cursor_factory=psycopg.ClientCursor,
        ))

    monkeypatch.setattr(service, "PostgresStore", migration_store)
    migrated = []

    def checkpoint(observed_state):
        if observed_state != state:
            return
        before = _database_bytes(store)
        for _ in range(2):
            service.migrate_database(environment)
            assert _database_bytes(store) == before
        migrated.append(observed_state)

    if state == "active_original":
        service.ensure_disabled_registration(store, registration_template(PILOT_BOOTSTRAP))
        with store.transaction() as cursor:
            cursor.execute(
                "UPDATE repositories SET enabled=true,active_policy_commit=%s,"
                "active_policy_hash=%s,policy_version=%s WHERE project_id=%s",
                ("a" * 40, "b" * 64, "synthetic-active-policy", PILOT_BOOTSTRAP.project_id),
            )
        checkpoint(state)
    else:
        # This performs real signed provision, rotation, owner rebind, activation
        # and activation replay. Migration must preserve every public-table row.
        _exercise_constitutional_provisioning(store, tmp_path, migration_checkpoint=checkpoint)
    assert migrated == [state]


@pytest.mark.parametrize("field,value", [
    ("project_id", "foreign-project"),
    ("organization_id", "foreign-organization"),
    ("git_host_repository_id", "900000000099"),
    ("service_identity", "github-app:foreign-service"),
    ("target_branch", "foreign-branch"),
    ("canonical_remote", "https://github.com/ApprovedPilotOwner/foreign-repository.git"),
])
def test_default_registration_rejects_foreign_pilot_scope(isolated_deployment_store, field, value):
    from psycopg import sql
    from agentic_task import pilot_service as service
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    from test_deployment_profile import registration_template
    store = isolated_deployment_store
    template = registration_template(PILOT_BOOTSTRAP)
    service.ensure_disabled_registration(store, template)
    with store.transaction() as cursor:
        if field == "organization_id":
            cursor.execute("INSERT INTO organizations(id,name) VALUES (%s,%s)",
                           (value, "Synthetic foreign organization"))
        cursor.execute(sql.SQL("UPDATE repositories SET {}=%s WHERE project_id=%s").format(
            sql.Identifier(field)), (value, PILOT_BOOTSTRAP.project_id))
    before = _database_bytes(store)
    with pytest.raises(service.ConfigurationError, match="(outside|identity fields|already registered)"):
        service.ensure_disabled_registration(store, template)
    assert _database_bytes(store) == before


def test_explicit_pilot_context_still_requires_inactive_registration(isolated_deployment_store):
    from agentic_task import pilot_service as service
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    from test_deployment_profile import registration_template
    store = isolated_deployment_store
    template = registration_template(PILOT_BOOTSTRAP)
    service.ensure_disabled_registration(store, template)
    with store.transaction() as cursor:
        cursor.execute("UPDATE repositories SET enabled=true WHERE project_id=%s",
                       (PILOT_BOOTSTRAP.project_id,))
    before = _database_bytes(store)
    with pytest.raises(service.ConfigurationError, match="disabled with null active policy fields"):
        service.ensure_disabled_registration(store, template, context=PILOT_BOOTSTRAP)
    assert _database_bytes(store) == before
