from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
import json
from pathlib import Path

import pytest

from agentic_task.deployment_profile import (
    DeploymentProfile,
    DeploymentProfileError,
    PILOT_BOOTSTRAP,
    require_pilot,
    pilot_context,
)
from agentic_task import pilot_service as service


def synthetic_business_app() -> DeploymentProfile:
    """Deliberately invented fixture values; no operational tenant identifiers."""
    return DeploymentProfile(
        organization_id="synthetic-business-app-domain",
        project_id="synthetic-business-app-project",
        canonical_remote="https://github.com/SyntheticPerson/synthetic-business-app.git",
        git_host_repository_id="900000000001",
        github_owner="SyntheticPerson",
        github_repository="synthetic-business-app",
        service_identity="github-app:synthetic-business-app",
        target_branch="fixture-main",
        policy_path=".agents/synthetic-policy.json",
        integration_app_slug="synthetic-business-app",
        governance_check="synthetic/quorum",
        isolated_verification_check="synthetic/isolated",
        required_check_apps={"synthetic-ci": 900001},
    )


def registration_template(context: DeploymentProfile) -> dict:
    return {
        "schema_version": "1.0",
        "organization_name": "Synthetic test " + context.organization_id,
        "organization_id": context.organization_id,
        "project_id": context.project_id,
        "canonical_remote": context.canonical_remote,
        "git_host_repository_id": context.git_host_repository_id,
        "service_identity": context.service_identity,
        "target_branch": context.target_branch,
        "enabled": False,
        "active_policy_commit": None,
        "active_policy_hash": None,
        "policy_version": None,
    }


def test_context_is_deeply_immutable_and_independent():
    raw = synthetic_business_app().to_dict()
    context = DeploymentProfile.from_mapping(raw)
    digest = context.digest
    raw["required_check_apps"]["synthetic-ci"] = 42
    raw["project_id"] = "other"
    assert context.digest == digest
    assert context.required_check_apps["synthetic-ci"] == 900001
    with pytest.raises(TypeError):
        context.required_check_apps["synthetic-ci"] = 42
    with pytest.raises(FrozenInstanceError):
        context.project_id = "other"
    assert DeploymentProfile.from_json(json.dumps(context.to_dict())) == context
    assert context.digest != PILOT_BOOTSTRAP.digest


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", "2"),
        ("protection_selector", "personal-rulesets"),
        ("git_host_repository_id", True),
        ("git_host_repository_id", 123),
        ("git_host_repository_id", "0123"),
        ("project_id", "replace-project"),
        ("github_owner", "AnotherOwner"),
        ("service_identity", "github-app:other"),
        ("required_check_apps", {"synthetic-ci": True}),
        ("required_check_apps", {}),
        ("target_branch", "../main"),
        ("target_branch", "main@{1}"),
        ("target_branch", "main.lock"),
        ("target_branch", "main//x"),
        ("target_branch", "main/"),
        ("target_branch", "HEAD"),
        ("policy_path", ".agents/../secrets.json"),
        ("canonical_remote", "https://github.com:443/SyntheticPerson/synthetic-business-app.git"),
        ("canonical_remote", "https://someone@github.com/SyntheticPerson/synthetic-business-app.git"),
        ("canonical_remote", "https://github.com/SyntheticPerson/synthetic-business-app.git?q=1"),
        ("canonical_remote", "https://github.com/SyntheticPerson/synthetic-business-app.git#fragment"),
        ("canonical_remote", "http://github.com/SyntheticPerson/synthetic-business-app.git"),
    ],
)
def test_context_rejects_malformed_bindings(field, value):
    with pytest.raises(DeploymentProfileError):
        replace(synthetic_business_app(), **{field: value})


def test_context_rejects_unknown_and_duplicate_fields():
    raw = synthetic_business_app().to_dict()
    with pytest.raises(DeploymentProfileError):
        DeploymentProfile.from_mapping({**raw, "owner_type": "Organization"})
    text = json.dumps(raw).replace(
        '"synthetic-ci": 900001', '"synthetic-ci": 900001, "synthetic-ci": 900002'
    )
    with pytest.raises(DeploymentProfileError, match="duplicate"):
        DeploymentProfile.from_json(text)
    with pytest.raises(DeploymentProfileError, match="distinct"):
        replace(synthetic_business_app(), governance_check="synthetic-ci")


def test_active_guard_checks_full_reviewed_settings_and_preserves_rebound_owner():
    require_pilot(pilot_context("https://github.com/ApprovedPilotOwner/example-consumer.git"))
    for field, value in [
        ("required_check_apps", {"lint": 1}),
        ("policy_path", ".agents/other.json"),
        ("git_host_repository_id", "900000000099"),
        ("organization_id", "other-domain"),
        ("target_branch", "other-main"),
        ("governance_check", "other/quorum"),
        ("isolated_verification_check", "other/isolated"),
    ]:
        with pytest.raises(DeploymentProfileError, match="exact reviewed"):
            require_pilot(replace(PILOT_BOOTSTRAP, **{field: value}))


class NoEffects:
    def __getattr__(self, name):
        raise AssertionError(f"unexpected effect: {name}")


@pytest.mark.parametrize(
    "context",
    [
        synthetic_business_app(),
        replace(PILOT_BOOTSTRAP, required_check_apps={"lint": 1}),
        replace(
            synthetic_business_app(),
            target_branch="main",
            protection_selector="personal-update-ruleset-plus-classic-v1",
        ),
    ]
)
def test_active_entry_points_refuse_before_effects(context, monkeypatch):
    def forbidden_store(*args, **kwargs):
        raise AssertionError("active store must not be constructed")

    monkeypatch.setattr(service, "PostgresStore", forbidden_store)
    with pytest.raises(service.ConfigurationError):
        service.GovernanceBackendFactory(
            NoEffects(), b"s" * 32, canonical_remote=context.canonical_remote, context=context
        )
    # create/restore independently enforce the guard even if a factory was tampered in memory.
    factory = object.__new__(service.GovernanceBackendFactory)
    factory.context, factory.canonical_remote = context, context.canonical_remote
    with pytest.raises(service.ConfigurationError):
        factory.create()
    with pytest.raises(service.ConfigurationError):
        factory.restore({})
    with pytest.raises(service.ConfigurationError):
        service.PilotGitHubMergeGateway(
            NoEffects(),
            project_id=context.project_id,
            git_host_repository_id=context.git_host_repository_id,
            repository=f"{context.github_owner}/{context.github_repository}",
            target_branch=context.target_branch,
            required_checks=tuple(context.required_check_apps),
            policy_version="test",
            policy_commit="a" * 40,
            policy_hash="b" * 64,
            integration_app_id=42,
            isolated_verification_check=context.isolated_verification_check,
            context=context,
        )
    with pytest.raises(service.ConfigurationError):
        service.build_github_merge_gateway({}, registration_template(context), context=context)
    with pytest.raises(service.ConfigurationError):
        service.assignment_credential_issuer(b"s" * 32, NoEffects(), context=context)
    monkeypatch.setattr(service, "database_dsn", lambda environment: "synthetic-dsn")
    with pytest.raises(service.ConfigurationError, match="exact reviewed pilot deployment"):
        service.build_application({"AGENTIC_DB_USER": "agentic_runtime"}, context=context)


@pytest.mark.parametrize("personal", [False, True])
def test_synthetic_business_app_only_accepts_disabled_policy_evidence(tmp_path: Path, personal):
    context = synthetic_business_app()
    if personal:
        context = replace(
            context, target_branch="main",
            protection_selector="personal-update-ruleset-plus-classic-v1",
        )
    registration = {**registration_template(context), "emergency_stopped_at": None}
    bundle = {
        name: registration[name]
        for name in (
            "organization_id",
            "project_id",
            "canonical_remote",
            "git_host_repository_id",
            "target_branch",
        )
    }
    bundle.update(
        schema_version="1.0",
        policy=None,
        policy_commit=None,
        verification=None,
        signature=None,
        verified_at=None,
        expires_at=None,
    )
    path = tmp_path / "synthetic-inactive.json"
    path.write_text(json.dumps(bundle))
    evidence, policy = service.derive_policy_evidence(
        path, registration, b"s" * 32, context=context
    )
    assert (
        policy is None
        and evidence["active"] is False
        and evidence["protected_branch_verified"] is False
        and evidence["project_id"] == context.project_id
    )
    registration["enabled"] = True
    with pytest.raises(service.ConfigurationError):
        service.derive_policy_evidence(path, registration, b"s" * 32, context=context)
    registration["emergency_stopped_at"] = "2026-01-01T00:00:00Z"
    stopped, stopped_policy = service.derive_policy_evidence(
        path, registration, b"s" * 32, context=context
    )
    assert stopped_policy is None
    assert stopped["active"] is False and stopped["protected_branch_verified"] is False
    assert json.loads(path.read_text()) == bundle


def test_invalid_registration_template_has_no_effects():
    context = synthetic_business_app()
    template = registration_template(context)
    for update in (
        {"enabled": True},
        {"enabled": 0},
        {"active_policy_hash": "a" * 64},
        {"project_id": "another"},
        {"organization_id": "another"},
        {"unknown_selector": "another"},
        {"git_host_repository_id": True},
    ):
        with pytest.raises(service.ConfigurationError):
            service.ensure_disabled_registration(
                NoEffects(), {**template, **update}, context=context
            )


def test_personal_selector_roundtrips_without_extending_active_authority():
    context = replace(
        synthetic_business_app(), target_branch="main",
        protection_selector="personal-update-ruleset-plus-classic-v1",
    )
    raw = context.to_dict()
    restored = DeploymentProfile.from_json(json.dumps(raw))
    assert restored == context
    assert set(raw) == set(PILOT_BOOTSTRAP.to_dict())
    assert restored.schema_version == "1"
    assert PILOT_BOOTSTRAP.protection_selector == "github-classic-organization-v1"
    raw["required_check_apps"]["synthetic-ci"] = 42
    assert restored.required_check_apps["synthetic-ci"] == 900001
    with pytest.raises(TypeError):
        restored.required_check_apps["synthetic-ci"] = 42
    with pytest.raises(FrozenInstanceError):
        restored.protection_selector = "github-classic-organization-v1"
    with pytest.raises(DeploymentProfileError, match="exact reviewed"):
        require_pilot(context)
    with pytest.raises(DeploymentProfileError, match="exact reviewed"):
        require_pilot(replace(
            PILOT_BOOTSTRAP,
            protection_selector="personal-update-ruleset-plus-classic-v1",
        ))
    rebound = pilot_context("https://github.com/ApprovedPilotOwner/example-consumer.git")
    require_pilot(rebound)
    assert rebound.protection_selector == "github-classic-organization-v1"
