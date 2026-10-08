from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agentic_task import operator_signer as signer
from agentic_task import pilot_provisioning as provisioner


ROOT = Path(__file__).parents[1]
BOOTSTRAP_REMOTE = "https://github.com/TobiasEdman/example-consumer.git"
def _operator_manifest(private_key: Ed25519PrivateKey) -> dict[str, object]:
    manifest = provisioner.load_manifest(ROOT / "deploy" / "provisioning.example.json")

    def materialize(value: object) -> object:
        if isinstance(value, str) and value.startswith("replace-"):
            return "test-" + value.removeprefix("replace-")
        if isinstance(value, list):
            return [materialize(item) for item in value]
        if isinstance(value, dict):
            return {key: materialize(item) for key, item in value.items()}
        return value

    manifest = materialize(manifest)
    assert isinstance(manifest, dict)
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    manifest["devices"][0]["ed25519_public_key"] = "ed25519:" + base64.b64encode(
        public_key
    ).decode("ascii")
    manifest["devices"][0]["public_key_fingerprint"] = (
        "sha256:" + hashlib.sha256(public_key).hexdigest()
    )
    second_public_key = Ed25519PrivateKey.generate().public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    manifest["devices"][1]["ed25519_public_key"] = "ed25519:" + base64.b64encode(
        second_public_key
    ).decode("ascii")
    manifest["devices"][1]["public_key_fingerprint"] = (
        "sha256:" + hashlib.sha256(second_public_key).hexdigest()
    )
    return manifest


def _write_operator_key(path: Path, private_key: Ed25519PrivateKey) -> None:
    path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)


def test_example_manifest_is_complete_and_repository_scoped(tmp_path: Path) -> None:
    source = ROOT / "deploy" / "provisioning.example.json"
    manifest = provisioner.load_manifest(source)
    assert manifest["repository"]["project_id"] == "example-consumer-pilot"
    assert {human["external_subject"] for human in manifest["humans"]} == {
        "github:TobiasEdman",
        "github:colleague-b",
    }
    proposer_humans = {
        principal["human_principal_id"]
        for principal in manifest["principals"]
        if "proposer" in principal["roles"]
    }
    assert proposer_humans == {"human:tobias", "human:colleague_b"}

    manifest["repository"]["git_host_repository_id"] = "other-repository"
    path = tmp_path / "wrong.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(provisioner.ProvisioningError, match="another repository"):
        provisioner.load_manifest(path)

    manifest["repository"]["git_host_repository_id"] = provisioner.GIT_HOST_REPOSITORY_ID
    manifest["repository"]["canonical_remote"] = (
        "https://github.com/ApprovedPilotOwner/example-consumer.git"
    )
    path.write_text(json.dumps(manifest))
    assert provisioner.load_manifest(path)["repository"]["canonical_remote"].startswith(
        "https://github.com/ApprovedPilotOwner/"
    )

    manifest["repository"]["canonical_remote"] = (
        "https://github.com/ApprovedPilotOwner/another-repository.git"
    )
    path.write_text(json.dumps(manifest))
    with pytest.raises(provisioner.ProvisioningError, match="outside the pilot"):
        provisioner.load_manifest(path)


def test_manifest_rejects_unsatisfiable_worker_topology(tmp_path: Path) -> None:
    manifest = json.loads((ROOT / "deploy" / "provisioning.example.json").read_text())
    manifest["principals"] = [
        principal
        for principal in manifest["principals"]
        if principal["worker_roles"] != ["integration"]
    ]
    path = tmp_path / "missing-integration.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(provisioner.ProvisioningError, match="constitutional worker role"):
        provisioner.load_manifest(path)


def test_manifest_rejects_hidden_parent_delegation(tmp_path: Path) -> None:
    manifest = json.loads((ROOT / "deploy" / "provisioning.example.json").read_text())
    manifest["principals"][1]["parent_agent_principal_id"] = manifest["principals"][0][
        "agent_principal_id"
    ]
    path = tmp_path / "hidden-parent.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(provisioner.ProvisioningError, match="lineage or root"):
        provisioner.load_manifest(path)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("vendor", "anthropic"),
        ("runtime", "claude"),
        ("model_family", "anthropic-claude"),
        ("runtime", "invented-runtime"),
    ],
)
def test_manifest_rejects_unverified_vendor_labels(
    tmp_path: Path, field: str, value: str
) -> None:
    manifest = json.loads((ROOT / "deploy" / "provisioning.example.json").read_text())
    manifest["principals"][0][field] = value
    path = tmp_path / "forged-vendor.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(provisioner.ProvisioningError, match="vendor provenance"):
        provisioner.load_manifest(path)


def test_example_manifest_cannot_be_provisioned_with_placeholders() -> None:
    manifest = provisioner.load_manifest(ROOT / "deploy" / "provisioning.example.json")
    with pytest.raises(provisioner.ProvisioningError, match="placeholders"):
        provisioner._require_materialized_manifest(manifest)


def test_raw_tokens_are_written_only_to_idempotent_private_files(tmp_path: Path) -> None:
    catalog = {"schema_version": "1.0", "project_id": "example-consumer-pilot"}
    token_directory = tmp_path / "tokens"
    catalog_path = tmp_path / "worker-catalog.json"
    provisioner.write_outputs(
        catalog=catalog,
        tokens={"credential-1": "agv1.body.signature"},
        catalog_path=catalog_path,
        token_directory=token_directory,
    )
    token_path = token_directory / "credential-1.token"
    assert token_path.read_text() == "agv1.body.signature\n"
    assert catalog_path.read_text() == json.dumps(catalog, indent=2, sort_keys=True) + "\n"
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert catalog_path.stat().st_mode & 0o777 == 0o600
    assert token_directory.stat().st_mode & 0o777 == 0o700

    # An exact rerun is harmless; a changed raw credential is never overwritten.
    provisioner.write_outputs(
        catalog=catalog,
        tokens={"credential-1": "agv1.body.signature"},
        catalog_path=catalog_path,
        token_directory=token_directory,
    )
    with pytest.raises(provisioner.ProvisioningError, match="differs"):
        provisioner.write_outputs(
            catalog=catalog,
            tokens={"credential-1": "agv1.different.signature"},
            catalog_path=catalog_path,
            token_directory=token_directory,
        )


def test_raw_token_filename_cannot_escape_private_directory(tmp_path: Path) -> None:
    with pytest.raises(provisioner.ProvisioningError, match="unsafe"):
        provisioner.write_outputs(
            catalog={"schema_version": "1.0", "project_id": "example-consumer-pilot"},
            tokens={"../escaped": "agv1.body.signature"},
            catalog_path=tmp_path / "worker-catalog.json",
            token_directory=tmp_path / "tokens",
        )
    assert not (tmp_path / "escaped.token").exists()


def test_database_password_never_appears_unescaped_in_dsn(tmp_path: Path) -> None:
    password = tmp_path / "db-password"
    password.write_text("safe:/?#[]@ password with spaces")
    os.chmod(password, 0o600)
    dsn = provisioner.database_dsn(
        password,
        host="127.0.0.1",
        port=5432,
        user="agentic_governance",
        database="agentic_governance",
        sslmode="require",
    )
    assert "safe:/?#[]@ password" not in dsn
    assert "safe%3A%2F%3F%23%5B%5D%40%20password%20with%20spaces" in dsn


def test_operator_authorization_is_manifest_device_signed() -> None:
    manifest = provisioner.load_manifest(ROOT / "deploy" / "provisioning.example.json")
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    manifest["devices"][0]["ed25519_public_key"] = "ed25519:" + base64.b64encode(public_key).decode(
        "ascii"
    )
    manifest["devices"][0]["public_key_fingerprint"] = (
        "sha256:" + hashlib.sha256(public_key).hexdigest()
    )
    payload = {
        "schema_version": "1.0",
        "project_id": provisioner.PROJECT_ID,
        "operation": "pilot.identity.provision",
        "manifest_sha256": provisioner._canonical_hash(manifest),
        "human_principal_id": "human:tobias",
        "device_id": "replace-tobias-device-id",
        "issued_at": 1_000,
        "expires_at": 1_300,
        "nonce": "offline-operator-authorization-nonce",
    }
    signature = private_key.sign(
        b"multi-agentic-operator-authorization-v1\0" + provisioner._canonical_bytes(payload)
    )
    artifact = {
        **payload,
        "signature": "ed25519:" + base64.b64encode(signature).decode("ascii"),
    }
    authorization = provisioner.verify_operator_authorization(
        artifact,
        manifest,
        operation="pilot.identity.provision",
        now_epoch=1_001,
    )
    assert authorization.human_principal_id == "human:tobias"

    artifact["nonce"] = "tampered-operator-authorization-nonce"
    with pytest.raises(provisioner.ProvisioningError, match="signature"):
        provisioner.verify_operator_authorization(
            artifact,
            manifest,
            operation="pilot.identity.provision",
            now_epoch=1_001,
        )


def test_offline_signer_writes_new_private_exact_authorization(tmp_path: Path) -> None:
    private_key = Ed25519PrivateKey.generate()
    manifest = _operator_manifest(private_key)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    key_path = tmp_path / "operator.pem"
    _write_operator_key(key_path, private_key)
    output_directory = tmp_path / "authorizations"
    output_directory.mkdir(mode=0o700)
    output_path = output_directory / "provision.json"

    artifact = signer.sign_authorization(
        manifest_path=manifest_path,
        private_key_path=key_path,
        output_path=output_path,
        operation="pilot.identity.provision",
        human_principal_id="human:tobias",
        device_id="test-tobias-device-id",
        ttl_seconds=120,
        now_epoch=1_000,
        nonce="offline-operator-authorization-nonce",
    )

    assert json.loads(output_path.read_text()) == artifact
    assert output_path.stat().st_mode & 0o777 == 0o600
    verified = provisioner.verify_operator_authorization(
        artifact,
        manifest,
        operation="pilot.identity.provision",
        now_epoch=1_001,
    )
    assert verified.device_id == "test-tobias-device-id"
    with pytest.raises(provisioner.ProvisioningError, match="already exists"):
        signer.sign_authorization(
            manifest_path=manifest_path,
            private_key_path=key_path,
            output_path=output_path,
            operation="pilot.identity.provision",
            human_principal_id="human:tobias",
            device_id="test-tobias-device-id",
            now_epoch=1_001,
        )


def test_offline_signer_rejects_symlink_or_wrong_device_key(tmp_path: Path) -> None:
    private_key = Ed25519PrivateKey.generate()
    manifest = _operator_manifest(private_key)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    key_path = tmp_path / "operator.pem"
    _write_operator_key(key_path, private_key)
    linked_key = tmp_path / "linked.pem"
    linked_key.symlink_to(key_path)
    output_directory = tmp_path / "authorizations"
    output_directory.mkdir(mode=0o700)

    with pytest.raises(provisioner.ProvisioningError, match="0600 regular file"):
        signer.sign_authorization(
            manifest_path=manifest_path,
            private_key_path=linked_key,
            output_path=output_directory / "symlink.json",
            operation="pilot.identity.provision",
            human_principal_id="human:tobias",
            device_id="test-tobias-device-id",
        )

    _write_operator_key(key_path, Ed25519PrivateKey.generate())
    with pytest.raises(provisioner.ProvisioningError, match="does not match"):
        signer.sign_authorization(
            manifest_path=manifest_path,
            private_key_path=key_path,
            output_path=output_directory / "mismatch.json",
            operation="pilot.identity.provision",
            human_principal_id="human:tobias",
            device_id="test-tobias-device-id",
        )


def test_repository_rebind_is_signed_inactive_repo_id_bound_and_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_key = Ed25519PrivateKey.generate()
    manifest = _operator_manifest(private_key)
    target_remote = "https://github.com/ApprovedPilotOwner/example-consumer.git"
    manifest["repository"]["canonical_remote"] = target_remote
    artifact = signer.build_authorization(
        manifest,
        private_key,
        operation="pilot.repository.rebind",
        human_principal_id="human:tobias",
        device_id="test-tobias-device-id",
        issued_at=1_000,
        ttl_seconds=120,
        nonce="repository-rebind-authorization-nonce",
    )
    authorization = provisioner.verify_operator_authorization(
        artifact,
        manifest,
        operation="pilot.repository.rebind",
        now_epoch=1_001,
    )
    old_manifest = json.loads(json.dumps(manifest))
    old_manifest["repository"]["canonical_remote"] = BOOTSTRAP_REMOTE
    old_catalog_hash = provisioner._canonical_hash(provisioner._build_catalog(old_manifest))

    def derive(
        _path: Path,
        registration: dict[str, object],
        _key: bytes,
        **kwargs: object,
    ) -> tuple[dict[str, object], dict[str, object]]:
        assert registration["canonical_remote"] == target_remote
        assert kwargs["expected_integration_app_id"] == 4242
        return (
            {
                "canonical_remote": target_remote,
                "protected_branch_verified": True,
                "registration_matches": False,
                "policy_version": "2026-08-21.1",
                "policy_commit": "a" * 40,
                "policy_hash": "b" * 64,
                "verified_at": 1_001,
                "expires_at": 1_121,
            },
            {"repository": {"canonical_remote": target_remote}},
        )

    monkeypatch.setattr(provisioner.pilot_service, "derive_policy_evidence", derive)

    class Cursor:
        def __init__(self) -> None:
            self.next_row: tuple[object, ...] | None = None
            self.remote = BOOTSTRAP_REMOTE
            self.audit: tuple[object, ...] | None = None
            self.authorization_consumed = False

        def execute(self, query: str, params: tuple[object, ...] = ()) -> None:
            statement = " ".join(query.split())
            self.next_row = None
            if statement.startswith("SELECT pg_advisory_xact_lock"):
                return
            if statement.startswith("SELECT project_id,organization_id,service_identity"):
                self.next_row = (
                    provisioner.PROJECT_ID,
                    provisioner.ORGANIZATION_ID,
                    provisioner.SERVICE_IDENTITY,
                    self.remote,
                    provisioner.GIT_HOST_REPOSITORY_ID,
                    provisioner.TARGET_BRANCH,
                    False,
                    None,
                    None,
                    None,
                    None,
                )
                return
            if statement.startswith("SELECT count(*) FROM coordination_snapshots"):
                self.next_row = (0,)
                return
            if "event_type='pilot.identity_provisioned'" in statement:
                self.next_row = (
                    provisioner.ORGANIZATION_ID,
                    {"worker_catalog_hash": old_catalog_hash},
                )
                return
            if statement.startswith("SELECT m.constitutional_admin"):
                self.next_row = (
                    True,
                    None,
                    authorization.human_principal_id,
                    authorization.ed25519_public_key,
                    authorization.public_key_fingerprint,
                    None,
                )
                return
            if statement.startswith("SELECT authorization_hash"):
                return
            if statement.startswith("INSERT INTO operator_authorizations"):
                self.authorization_consumed = True
                self.next_row = (authorization.authorization_hash,)
                return
            if statement.startswith("SELECT extract(epoch FROM clock_timestamp())"):
                self.next_row = (1_001,)
                return
            if statement.startswith("UPDATE repositories SET canonical_remote"):
                assert params == (
                    target_remote,
                    provisioner.PROJECT_ID,
                    BOOTSTRAP_REMOTE,
                    provisioner.GIT_HOST_REPOSITORY_ID,
                )
                self.remote = target_remote
                self.next_row = (target_remote,)
                return
            if statement.startswith("INSERT INTO audit_events"):
                data = json.loads(str(params[-1]))
                self.audit = (*params[1:7], data)
                return
            if statement.startswith("SELECT canonical_remote FROM repositories"):
                self.next_row = (self.remote,)
                return
            if statement.startswith("SELECT organization_id,project_id,human_principal_id"):
                self.next_row = self.audit
                return
            raise AssertionError(statement)

        def fetchone(self) -> tuple[object, ...] | None:
            row = self.next_row
            self.next_row = None
            return row

    cursor = Cursor()

    class Store:
        @contextmanager
        def transaction(self):  # type: ignore[no-untyped-def]
            yield cursor

    catalog = provisioner.rebind_repository(
        Store(),
        manifest,
        authorization,
        bundle_path=Path("/unused/signed-bundle.json"),
        policy_evidence_key=b"policy-evidence-key-with-at-least-thirty-two-bytes",
        integration_app_id=4242,
    )
    assert cursor.authorization_consumed is True
    assert cursor.remote == target_remote
    assert cursor.audit is not None
    assert cursor.audit[3] == "pilot.repository_rebound"
    assert all(clone["canonical_remote"] == target_remote for clone in catalog["clones"])

def test_rotation_requires_old_coordination_session_to_be_stopped_or_expired() -> None:
    live = {
        "session-1": {
            "status": "active",
            "expires_at": "2026-08-21T12:05:01Z",
        }
    }
    with pytest.raises(provisioner.ProvisioningError, match="stopped or expired"):
        provisioner._require_prior_session_stopped(live, "session-1", now_epoch=1_787_313_600)

    stopped = {
        "session-1": {
            "status": "stopped",
            "expires_at": "2026-08-21T12:05:01Z",
        }
    }
    provisioner._require_prior_session_stopped(
        stopped, "session-1", now_epoch=1_787_313_600
    )
    provisioner._require_prior_session_stopped({}, "session-never-started", now_epoch=0)

    first = provisioner._rotated_session_id("a" * 64, "principal-1")
    second = provisioner._rotated_session_id("b" * 64, "principal-1")
    assert first.startswith("pilot-session-")
    assert first != second


def _fixture_manifest(context, private_key):
    manifest = _operator_manifest(private_key)
    manifest["organization"]["id"] = context.organization_id
    manifest["repository"] = {name: getattr(context, name) for name in (
        "project_id", "canonical_remote", "git_host_repository_id", "service_identity", "target_branch")}
    return manifest


def _fixture_authorization(context, manifest, key, operation="pilot.identity.provision"):
    artifact = signer.build_authorization(manifest, key, operation=operation,
        human_principal_id="human:tobias", device_id="test-tobias-device-id", issued_at=1000,
        ttl_seconds=120, nonce="synthetic-authorization-nonce", context=context)
    return artifact, provisioner.verify_operator_authorization(artifact, manifest,
        operation=operation, now_epoch=1001, context=context)


def test_interleaved_context_catalogs_and_signed_wire_format(tmp_path):
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    from test_deployment_profile import synthetic_business_app
    key = Ed25519PrivateKey.generate()
    contexts = [PILOT_BOOTSTRAP, synthetic_business_app(), PILOT_BOOTSTRAP]
    for context in contexts:
        manifest = _fixture_manifest(context, key)
        path = tmp_path / "synthetic-manifest.json"
        path.write_text(json.dumps(manifest))
        assert provisioner.load_manifest(path, context=context) == manifest
        catalog = provisioner._build_catalog(manifest, context=context)
        artifact, authorization = _fixture_authorization(context, manifest, key)
        assert set(artifact) == provisioner.OPERATOR_AUTHORIZATION_FIELDS
        assert artifact["project_id"] == authorization.project_id == context.project_id
        assert authorization.manifest_identity == context.identity
        assert authorization.manifest_hash == provisioner._canonical_hash(manifest)
        assert catalog["project_id"] == context.project_id
        assert {item["canonical_remote"] for item in catalog["clones"]} == {context.canonical_remote}
        if context == PILOT_BOOTSTRAP:
            # Context threading must not change a single signed byte.
            without_context = signer.build_authorization(manifest, key, operation="pilot.identity.provision",
                human_principal_id="human:tobias", device_id="test-tobias-device-id", issued_at=1000,
                ttl_seconds=120, nonce="synthetic-authorization-nonce")
            assert artifact == without_context


@pytest.mark.parametrize("field", ["organization_id", "project_id", "canonical_remote", "git_host_repository_id", "service_identity", "target_branch"])
def test_manifest_identity_must_match_before_signing_or_verification(field):
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    key = Ed25519PrivateKey.generate()
    context = PILOT_BOOTSTRAP
    manifest = _fixture_manifest(context, key)
    artifact, _ = _fixture_authorization(context, manifest, key)
    if field == "organization_id":
        manifest["organization"]["id"] = "synthetic-other-domain"
    elif field == "canonical_remote":
        manifest["repository"][field] = "https://github.com/OtherOwner/example-consumer.git"
    else:
        manifest["repository"][field] = "different"
    with pytest.raises(provisioner.ProvisioningError, match="another repository"):
        _fixture_authorization(context, manifest, key)
    with pytest.raises(provisioner.ProvisioningError, match="another repository"):
        provisioner.verify_operator_authorization(artifact, manifest, operation="pilot.identity.provision",
            now_epoch=1001, context=context)


@pytest.mark.parametrize("operation", ["pilot.policy.activate", "pilot.repository.rebind", "pilot.credentials.rotate"])
def test_pax_signing_verification_and_all_consumers_reject_active_authority(operation):
    from test_deployment_profile import synthetic_business_app, NoEffects
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    key = Ed25519PrivateKey.generate()
    context = synthetic_business_app()
    manifest = _fixture_manifest(context, key)
    artifact, authorization = _fixture_authorization(context, manifest, key)
    with pytest.raises(provisioner.ProvisioningError, match="exact reviewed"):
        _fixture_authorization(context, manifest, key, operation)
    with pytest.raises(provisioner.ProvisioningError, match="exact reviewed"):
        provisioner.verify_operator_authorization(artifact, manifest, operation=operation,
            now_epoch=1001, context=context)
    consumers = [
        lambda: provisioner.provision(NoEffects(), manifest, b"s" * 32, authorization,
            ttl_seconds=300, now_epoch=1001, context=context),
        lambda: provisioner.rotate_credentials(NoEffects(), manifest, b"s" * 32, authorization,
            ttl_seconds=300, context=context),
        lambda: provisioner.rebind_repository(NoEffects(), manifest, authorization,
            bundle_path=Path("/unused"), policy_evidence_key=b"s" * 32, integration_app_id=42, context=context),
        lambda: provisioner.activate_registration(NoEffects(), authorization=authorization,
            manifest_hash=authorization.manifest_hash, bundle_path=Path("/unused"),
            policy_evidence_key=b"s" * 32, integration_app_id=42, context=context),
    ]
    for consume in consumers:
        with pytest.raises(provisioner.ProvisioningError, match="exact reviewed"):
            consume()
    # The same verified tenant authorization cannot be transplanted onto pilot.
    pilot_manifest = _fixture_manifest(PILOT_BOOTSTRAP, key)
    with pytest.raises(provisioner.ProvisioningError, match="selected context"):
        provisioner.provision(NoEffects(), pilot_manifest, b"s" * 32, authorization,
            ttl_seconds=300, now_epoch=1001, context=PILOT_BOOTSTRAP)


@pytest.mark.parametrize("field,value", [
    ("project_id", "synthetic-other-project"), ("manifest_identity", ("wrong",) * 6),
    ("manifest_hash", "f" * 64), ("operation", "pilot.other"),
])
def test_every_consumer_compares_retained_authorization_before_sql(field, value):
    from dataclasses import replace
    from test_deployment_profile import NoEffects
    from agentic_task.deployment_profile import PILOT_BOOTSTRAP
    key = Ed25519PrivateKey.generate()
    context = PILOT_BOOTSTRAP
    manifest = _fixture_manifest(context, key)
    for operation in ("pilot.identity.provision", "pilot.policy.activate", "pilot.repository.rebind", "pilot.credentials.rotate"):
        _, authorization = _fixture_authorization(context, manifest, key, operation)
        authorization = replace(authorization, **{field: value})
        kwargs = dict(bundle_path=Path("/unused"), policy_evidence_key=b"s" * 32, integration_app_id=42, context=context)
        with pytest.raises(provisioner.ProvisioningError, match="selected context"):
            if operation == "pilot.identity.provision":
                provisioner.provision(NoEffects(), manifest, b"s" * 32, authorization,
                    ttl_seconds=300, now_epoch=1001, context=context)
            elif operation == "pilot.policy.activate":
                provisioner.activate_registration(NoEffects(), authorization=authorization,
                    manifest_hash=provisioner._canonical_hash(manifest), **kwargs)
            elif operation == "pilot.repository.rebind":
                provisioner.rebind_repository(NoEffects(), manifest, authorization, **kwargs)
            else:
                provisioner.rotate_credentials(NoEffects(), manifest, b"s" * 32, authorization,
                    ttl_seconds=300, context=context)
