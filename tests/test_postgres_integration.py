from __future__ import annotations

import importlib.util
import base64
from datetime import datetime, timezone
import hashlib
import os
import json
from pathlib import Path
import sys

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
    assert store.apply_migrations(root / "migrations") == [1, 2, 3]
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
    root = Path(__file__).parents[1]
    script = root / "scripts" / "provision_pilot_identity.py"
    spec = importlib.util.spec_from_file_location("postgres_provisioner", script)
    assert spec is not None and spec.loader is not None
    provisioner = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = provisioner
    spec.loader.exec_module(provisioner)
    store = PostgresStore(DSN)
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

    verifier_path = root / "deploy" / "verify_protected_policy.py"
    verifier_spec = importlib.util.spec_from_file_location(
        "postgres_policy_verifier", verifier_path
    )
    assert verifier_spec is not None and verifier_spec.loader is not None
    verifier = importlib.util.module_from_spec(verifier_spec)
    sys.modules[verifier_spec.name] = verifier
    verifier_spec.loader.exec_module(verifier)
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
