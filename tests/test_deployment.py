from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
import plistlib
import re
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from agentic_task.approval import AgentIdentity, MonitorSignal, Role
from agentic_task.active_binding_contract import ACTIVE_BINDING_RECEIPT_FIELDS
from agentic_task.auth import CredentialIssuer, CredentialVerifier
from agentic_task.claim_authority import claim_authority_digest
from agentic_task.coordination import InMemoryCoordinationBackend
from agentic_task import pilot_service as pilot
from agentic_task import pilot_worker
from agentic_task import policy_verifier
from agentic_task.github_app import GitHubAppTransport, HTTPResponse as GitHubHTTPResponse
from agentic_task.governance_backend import (
    MergeCandidateRequest,
    MergeExecutionRequest,
    MonitorVerificationRequest,
    SubmissionVerificationRequest,
    TargetMovedError,
)
from agentic_task.github_integration import GitHubIntegration, GitHubTargetMoved
from agentic_task.goal_contract import goal_digest
from agentic_task.remote import (
    BearerCredential,
    HTTPRequest,
    HTTPResponse,
    RemoteAPIError,
    RemoteCoordinationBackend,
)
from agentic_task.service import CoordinationASGIApp, POLICY_BINDING_FIELDS, POLICY_EVIDENCE_FIELDS
from agentic_task.reviewer_policy import (
    REVIEWER_SYSTEM_POLICY_SHA256,
    REVIEWER_SYSTEM_POLICY_VERSION,
)


ROOT = Path(__file__).parents[1]
WORKER_PATH = ROOT / "src" / "agentic_task" / "pilot_worker.py"
HOOK_ADAPTER_PATH = ROOT / "deploy" / "hooks" / "agentic_prewrite_adapter.py"
HOOK_ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "agentic_prewrite_adapter", HOOK_ADAPTER_PATH
)
assert HOOK_ADAPTER_SPEC is not None and HOOK_ADAPTER_SPEC.loader is not None
hook_adapter = importlib.util.module_from_spec(HOOK_ADAPTER_SPEC)
sys.modules[HOOK_ADAPTER_SPEC.name] = hook_adapter
HOOK_ADAPTER_SPEC.loader.exec_module(hook_adapter)
def _worker_git() -> Path:
    executable = shutil.which("git")
    assert executable is not None
    return Path(executable).resolve()


def _worker_repository(path: Path) -> tuple[Path, Path, str]:
    repository = path.resolve()
    git = _worker_git()
    subprocess.run([str(git), "init", "-q", "-b", "main", str(repository)], check=True)
    subprocess.run(
        [
            str(git),
            "-C",
            str(repository),
            "remote",
            "add",
            "origin",
            pilot.BOOTSTRAP_CANONICAL_REMOTE,
        ],
        check=True,
    )
    return repository, git, hashlib.sha256(git.read_bytes()).hexdigest()


def test_worker_repository_binding_rechecks_every_topology_root(tmp_path: Path) -> None:
    repository, git, digest = _worker_repository(tmp_path / "worker-repo")
    binding = pilot_worker._require_repository(
        repository,
        pilot.BOOTSTRAP_CANONICAL_REMOTE,
        git,
        digest,
    )
    try:
        result = binding.run(
            [str(git), "-C", str(repository), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.strip() == ".git"

        parked = tmp_path / "parked-repo"
        repository.rename(parked)
        shutil.copytree(parked, repository)
        with pytest.raises(
            pilot_worker.WorkerConfigurationError, match="repository binding changed"
        ):
            binding.recheck()
    finally:
        binding.close()


def test_worker_repository_binding_rejects_config_alias_and_change(
    tmp_path: Path,
) -> None:
    repository, git, digest = _worker_repository(tmp_path / "worker-repo")
    config = repository / ".git/config"
    external = tmp_path / "external-config"
    external.write_bytes(config.read_bytes())
    config.unlink()
    config.symlink_to(external)
    with pytest.raises(pilot_worker.WorkerConfigurationError):
        pilot_worker._require_repository(
            repository,
            pilot.BOOTSTRAP_CANONICAL_REMOTE,
            git,
            digest,
        )

    config.unlink()
    config.write_bytes(external.read_bytes())
    binding = pilot_worker._require_repository(
        repository,
        pilot.BOOTSTRAP_CANONICAL_REMOTE,
        git,
        digest,
    )
    try:
        with config.open("ab") as handle:
            handle.write(b"\n[user]\n\tname = changed\n")
        with pytest.raises(pilot_worker.WorkerConfigurationError):
            binding.recheck()
    finally:
        binding.close()


def test_worker_repository_binding_supports_linked_worktree(tmp_path: Path) -> None:
    repository, git, digest = _worker_repository(tmp_path / "source")
    subprocess.run(
        [str(git), "-C", str(repository), "config", "user.name", "Test"], check=True
    )
    subprocess.run(
        [
            str(git),
            "-C",
            str(repository),
            "config",
            "user.email",
            "test@example.invalid",
        ],
        check=True,
    )
    (repository / "tracked.txt").write_text("base\n", encoding="utf-8")
    subprocess.run([str(git), "-C", str(repository), "add", "tracked.txt"], check=True)
    subprocess.run(
        [str(git), "-C", str(repository), "commit", "-qm", "base"], check=True
    )
    worktree = (tmp_path / "linked").resolve()
    subprocess.run(
        [
            str(git),
            "-C",
            str(repository),
            "worktree",
            "add",
            "-q",
            "-b",
            "worker-test",
            str(worktree),
        ],
        check=True,
    )

    binding = pilot_worker._require_repository(
        worktree,
        pilot.BOOTSTRAP_CANONICAL_REMOTE,
        git,
        digest,
    )
    try:
        binding.recheck()
    finally:
        binding.close()


@pytest.mark.parametrize("role", sorted(pilot_worker.ISOLATED_ROLES))
def test_worker_build_passes_digest_bound_git_to_every_isolated_role(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    repository, git, digest = _worker_repository(tmp_path / "worker-repo")
    files: dict[str, Path] = {}
    for name in (
        "governance-token",
        "policy-key",
        "attestation-key",
        "model-key",
        "git-read-token",
    ):
        path = tmp_path / name
        path.write_text((name + "-with-more-than-thirty-two-bytes").ljust(48, "x"))
        path.chmod(0o600)
        files[name] = path
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text("{}", encoding="utf-8")
    bundle_path = tmp_path / "policy-bundle.json"
    bundle_path.write_text("{}", encoding="utf-8")
    captured: list[tuple[Path, Path]] = []

    class FakeIsolatedRunner:
        def __init__(self, image: str, *, git: Path, docker: Path) -> None:
            self.image = image
            captured.append((git, docker))

    identity = pilot_worker.WorkerIdentityConfig(
        principal_id="worker-principal",
        human_principal_id="human-principal",
        delegation_root_id="delegation-root",
        device_id="device-id",
        clone_id="clone-id",
        worktree_id="worktree-id",
        runtime="codex",
        model="codex",
        model_family="openai-gpt-5",
        role=role,
    )
    budget = pilot_worker.ProviderUsageBudget(1000, 500, 1500, 100)
    rates = pilot_worker.ProviderCostRates(1, 1)
    policy_config = pilot_worker.WorkerPolicyConfig(
        binding=("commit", "hash", "version"),
        canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
        profile_hash="1" * 64,
        provider="openai",
        model="codex",
        call_budget=budget,
        assignment_budget=budget,
        cost_rates=rates,
        producer_id="pilot-isolated-runner-v1",
        image_reference=f"registry.invalid/runner@sha256:{'1' * 64}",
        verification_command=("pytest", "-q"),
    )
    monkeypatch.setattr(
        pilot_worker,
        "_load_policy",
        lambda *_: (
            {"canonical_remote": pilot.BOOTSTRAP_CANONICAL_REMOTE},
            {"policy_version": "test"},
        ),
    )
    monkeypatch.setattr(pilot, "load_worker_catalog", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(pilot_worker, "_identity_config", lambda *_args, **_kwargs: identity)
    monkeypatch.setattr(
        pilot_worker, "_policy_config", lambda *_args, **_kwargs: policy_config
    )
    monkeypatch.setattr(pilot_worker, "_provider", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(pilot_worker, "FsyncJSONLUsageSink", lambda *_args: object())
    monkeypatch.setattr(
        pilot_worker, "DirectModelJSONAdapter", lambda *_args, **_kwargs: object()
    )
    monkeypatch.setattr(pilot_worker, "IsolatedRunner", FakeIsolatedRunner)
    environment = {
        "AGENTIC_WORKER_PRINCIPAL_ID": identity.principal_id,
        "AGENTIC_WORKER_ROLE": role,
        "AGENTIC_GOVERNANCE_URL": "https://governance.example.invalid",
        "AGENTIC_WORKER_REPOSITORY": str(repository),
        "AGENTIC_WORKER_CATALOG_FILE": str(catalog_path),
        "AGENTIC_GIT_EXECUTABLE": str(git),
        "AGENTIC_GIT_SHA256": digest,
        "AGENTIC_DOCKER_EXECUTABLE": str(git),
        "AGENTIC_DOCKER_SHA256": digest,
        "AGENTIC_GOVERNANCE_TOKEN_FILE": str(files["governance-token"]),
        "AGENTIC_POLICY_EVIDENCE_KEY_FILE": str(files["policy-key"]),
        "AGENTIC_WORKER_ATTESTATION_KEY_FILE": str(files["attestation-key"]),
        "AGENTIC_MODEL_API_KEY_FILE": str(files["model-key"]),
        "AGENTIC_GIT_READ_TOKEN_FILE": str(files["git-read-token"]),
        "AGENTIC_POLICY_BUNDLE_FILE": str(bundle_path),
        "AGENTIC_MODEL_USAGE_LEDGER_FILE": str(tmp_path / "usage.jsonl"),
        "AGENTIC_WORKER_LOCK_FILE": str(tmp_path / "worker.lock"),
    }

    _daemon, process_lock = pilot_worker.build_daemon(environment)
    try:
        assert captured == [(git, git)]
    finally:
        process_lock.close()


def test_deploy_policy_commands_use_profile_bound_base_python() -> None:
    instructions = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
    assert instructions.count('"$OPERATOR_PYTHON" -I -S -B') >= 2
    assert '"$OPERATOR_PREFIX/bin/python" -I' not in instructions
    assert "uv run python deploy/verify_protected_policy.py" not in instructions
    assert instructions.count("agentic-policy-verify --") == 3
    assert "--replace-if-sha256 \"$CURRENT_POLICY_SHA256\"" in instructions
    assert "\n  --replace \\" not in instructions
    assert 'OPERATOR_PYTHON="$OPERATOR_RUNTIME_ROOT/local/bin/python3.12"' in instructions
    assert "--env-file deploy/compose.env.example" not in instructions
    assert "--manifest deploy/provisioning.json" not in instructions
    assert '--key-file "$OPERATOR_RELEASE_ROOT/policy-evidence.key"' not in instructions
    assert '"$AGENTIC_OPERATOR_POLICY_EVIDENCE_KEY_FILE"' in instructions
    assert 'json.load(open(sys.argv[1], encoding="utf-8"))["containerimage.digest"]' in instructions
    assert 'os.environ["AGENTIC_SERVICE_SOURCE_COMMIT"] == sys.argv[1]' in instructions
    assert 'docker buildx imagetools inspect "$AGENTIC_SERVICE_IMAGE_TAG"' not in instructions


def test_systemd_worker_enters_through_verified_long_running_profile() -> None:
    unit = (
        ROOT / "deploy/systemd/multi-agentic-pilot-worker@.service"
    ).read_text(encoding="utf-8")
    assert "EnvironmentFile=/etc/multi-agentic/workers/%i/worker.env" in unit
    assert (
        "ExecStart=/opt/multi-agentic-worker-runtime/runtime/local/bin/python3.12 "
        "-I -S -B -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled"
        in unit
    )
    assert "agentic_task/verified_toolchain.py" in unit
    assert "--governance-credential-root /etc/multi-agentic/workers/%i" in unit
    assert "agentic-pilot-worker -- --environment-file" in unit
    assert "/venv/bin/agentic-pilot-worker" not in unit
    worker_environment = (ROOT / "deploy/worker.env.example").read_text(
        encoding="utf-8"
    )
    assert "AGENTIC_DOCKER_EXECUTABLE=" in worker_environment
    assert "AGENTIC_DOCKER_SHA256=" in worker_environment


def test_compose_example_requires_one_external_active_contract() -> None:
    values = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in (ROOT / "deploy/compose.env.example").read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
    }
    assert values["AGENTIC_SERVICE_IMAGE"].startswith(
        "invalid.local/multi-agentic-governance-pilot:0.7.8@sha256:"
    )
    assert values["AGENTIC_POLICY_BUNDLE_DIR"] == "/absolute/operator/policy-output"
    assert values["AGENTIC_POLICY_BUNDLE_NAME"] == "protected-policy-bundle.json"
    assert values["AGENTIC_PROVISIONING_MANIFEST_FILE"] == (
        "/absolute/operator/operator-data/config/provisioning.json"
    )
    assert values["AGENTIC_POLICY_EVIDENCE_KEY_FILE"] == (
        "/absolute/operator/service-secrets/policy_evidence_key"
    )
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    for variable in (
        "AGENTIC_PROVISIONING_MANIFEST_FILE",
        "AGENTIC_POLICY_BUNDLE_DIR",
        "AGENTIC_POLICY_BUNDLE_NAME",
        "AGENTIC_WORKER_CATALOG_FILE",
    ):
        assert "${" + variable + ":?" in compose
    assert ":-./deploy" not in compose


def test_merge_recovery_overlay_is_private_and_explicit() -> None:
    overlay = (ROOT / "compose.merge-recovery.yaml").read_text(encoding="utf-8")
    environment = (ROOT / "deploy/compose.env.example").read_text(encoding="utf-8")

    assert "AGENTIC_PROCESS_MODE: dispatch-merges" in overlay
    assert 'profiles: ["merge-recovery"]' in overlay
    assert "ports: !reset []" in overlay
    assert "healthcheck:\n      disable: true" in overlay
    assert "AGENTIC_MERGE_RECOVERY_FILE" in overlay
    assert "AGENTIC_MERGE_RECOVERY_FILE=/absolute/operator/config/merge-recovery.json" in environment


def test_service_image_release_profile_is_digest_and_attestation_bound() -> None:
    instructions = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
    assert "--platform linux/arm64" in instructions
    assert "--build-arg SOURCE_COMMIT=" in instructions
    assert "--provenance=mode=max --sbom=true" in instructions
    assert "--metadata-file" in instructions
    assert "AGENTIC_SERVICE_IMAGE_DIGEST" in instructions
    assert "--network none --read-only --platform linux/arm64" in instructions
    assert "--entrypoint /app/.venv/bin/python" in instructions
    assert "sys.version_info[:3] == (3,12,14)" in instructions
    assert 'importlib.metadata.version("multi-agentic") == "0.7.8"' in instructions


def _secret_files(tmp_path: Path) -> dict[str, str]:
    values = {
        "AGENTIC_POSTGRES_BOOTSTRAP_PASSWORD_FILE": (
            b"migration-database-password-with-enough-entropy"
        ),
        "AGENTIC_POSTGRES_MIGRATION_PASSWORD_FILE": (
            b"migration-database-password-with-enough-entropy"
        ),
        "AGENTIC_POSTGRES_RUNTIME_PASSWORD_FILE": (
            b"runtime-database-password-with-enough-entropy"
        ),
        "AGENTIC_SIGNING_KEY_FILE": b"signing-key-with-at-least-thirty-two-bytes",
        "AGENTIC_SELECTION_SECRET_FILE": b"selection-key-distinct-and-at-least-32-bytes",
        "AGENTIC_POLICY_EVIDENCE_KEY_FILE": b"policy-evidence-key-distinct-and-at-least-32-bytes",
        "AGENTIC_WORKER_ATTESTATION_KEY_FILE": b"worker-attestation-key-distinct-and-at-least-32-bytes",
        "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE": b"not-used-while-inactive" * 32,
    }
    result: dict[str, str] = {}
    for name, value in values.items():
        path = tmp_path / name.lower()
        path.write_bytes(value)
        result[name] = str(path)
    return result


def _base_environment(tmp_path: Path) -> dict[str, str]:
    return {
        **_secret_files(tmp_path),
        "AGENTIC_DB_HOST": "postgres",
        "AGENTIC_DB_PORT": "5432",
        "AGENTIC_DB_NAME": "agentic_governance",
        "AGENTIC_DB_USER": "agentic_runtime",
        "AGENTIC_DB_SSLMODE": "disable",
        "AGENTIC_REGISTRATION_FILE": str(
            ROOT / "deploy" / "registrations" / "example-consumer-pilot.json"
        ),
        "AGENTIC_WORKER_CATALOG_FILE": str(ROOT / "deploy" / "worker-catalog.empty.json"),
        "AGENTIC_POLICY_BUNDLE_FILE": str(
            ROOT / "deploy" / "protected-policy-bundle.inactive.json"
        ),
    }


def _database_registration(
    *,
    enabled: bool = False,
    canonical_remote: str = pilot.BOOTSTRAP_CANONICAL_REMOTE,
) -> dict[str, Any]:
    return {
        "project_id": pilot.EXPECTED_PROJECT_ID,
        "organization_id": pilot.EXPECTED_ORGANIZATION_ID,
        "canonical_remote": canonical_remote,
        "git_host_repository_id": pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
        "service_identity": pilot.EXPECTED_SERVICE_IDENTITY,
        "target_branch": pilot.EXPECTED_TARGET_BRANCH,
        "enabled": enabled,
        "active_policy_commit": None,
        "active_policy_hash": None,
        "policy_version": None,
        "emergency_stopped_at": None,
    }


def _policy(
    canonical_remote: str = pilot.BOOTSTRAP_CANONICAL_REMOTE,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "project_id": pilot.EXPECTED_PROJECT_ID,
        "service_identity": pilot.EXPECTED_SERVICE_IDENTITY,
        "policy_version": "2026-08-21.1",
        "repository": {
            "canonical_remote": canonical_remote,
            "git_host_repository_id": pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
        },
        "target_branches": [pilot.EXPECTED_TARGET_BRANCH],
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
            "command_sha256": pilot._canonical_hash(["pytest", "-q"]),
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


def _signed_bundle(policy: dict[str, Any], key: bytes, *, commit: str = "a" * 40) -> dict[str, Any]:
    verified_at = int(datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc).timestamp())
    canonical_remote, owner, repository = pilot.pilot_remote_identity(
        policy["repository"]["canonical_remote"]
    )
    payload = {
        "schema_version": "1.0",
        "organization_id": pilot.EXPECTED_ORGANIZATION_ID,
        "project_id": pilot.EXPECTED_PROJECT_ID,
        "canonical_remote": canonical_remote,
        "git_host_repository_id": pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
        "target_branch": pilot.EXPECTED_TARGET_BRANCH,
        "policy_commit": commit,
        "policy": policy,
        "verified_at": verified_at,
        "expires_at": verified_at + 300,
        "verification": {
            "source": "authenticated-github-api",
            "repository_full_name": f"{owner}/{repository}",
            "repository_private": True,
            "repository_owner_type": "Organization",
            "organization_owned": True,
            "default_branch": "main",
            "branch_protected": True,
            "branch_protection_hash": "c" * 64,
            "protection": {
                "strict_app_bound_status_checks": True,
                "pull_request_review_gate_absent": True,
                "integration_app_only": True,
                "admins_enforced": True,
                "force_pushes_blocked": True,
                "deletions_blocked": True,
            },
            "required_check_apps": pilot.REQUIRED_GITHUB_CHECK_APPS,
            "integration_app_id": 4242,
            "integration_app_slug": "example-consumer-governance",
            "policy_blob_sha": "b" * 40,
        },
    }
    return {**payload, "signature": policy_verifier.sign_bundle(payload, key)}


def _worker_identity(
    *,
    runtime: str = "codex",
    model: str = "gpt-5",
    model_family: str = "openai-gpt-5",
) -> pilot_worker.WorkerIdentityConfig:
    return pilot_worker.WorkerIdentityConfig(
        principal_id="worker-1",
        human_principal_id="human-1",
        delegation_root_id="root-1",
        device_id="device-1",
        clone_id="clone-1",
        worktree_id="worktree-1",
        runtime=runtime,
        model=model,
        model_family=model_family,
        role="correctness",
    )


def _worker_policy_environment() -> dict[str, str]:
    return {
        "AGENTIC_WORKER_VERIFICATION_IMAGE": f"registry.invalid/pilot@sha256:{'1' * 64}",
        "AGENTIC_WORKER_VERIFICATION_COMMAND_JSON": '["pytest","-q"]',
    }


def test_worker_launcher_selects_only_the_exact_policy_model_profile() -> None:
    policy = _policy()
    evidence = {
        "policy_version": policy["policy_version"],
        "policy_commit": "a" * 40,
        "policy_hash": pilot._canonical_hash(policy),
        "canonical_remote": pilot.BOOTSTRAP_CANONICAL_REMOTE,
    }
    configured = pilot_worker._policy_config(
        evidence,
        policy,
        _worker_identity(),
        _worker_policy_environment(),
    )
    assert configured.provider == "openai"
    assert configured.model == "gpt-5"
    assert configured.call_budget.max_output_tokens == 500
    assert configured.assignment_budget.max_total_tokens == 4500
    assert configured.image_reference.endswith(policy["worker_attestation"]["image_digest"])

    with pytest.raises(pilot_worker.WorkerConfigurationError, match="exact model profile"):
        pilot_worker._policy_config(
            evidence,
            {**policy, "model_usage": None},
            _worker_identity(),
            _worker_policy_environment(),
        )
    with pytest.raises(pilot_worker.WorkerConfigurationError, match="provenance"):
        pilot_worker._policy_config(
            evidence,
            policy,
            _worker_identity(runtime="claude"),
            _worker_policy_environment(),
        )


def test_worker_launcher_rejects_policy_artifact_placeholders() -> None:
    policy = _policy()
    policy["worker_attestation"]["image_digest"] = f"sha256:{'0' * 64}"
    evidence = {
        "policy_version": policy["policy_version"],
        "policy_commit": "a" * 40,
        "policy_hash": pilot._canonical_hash(policy),
        "canonical_remote": pilot.BOOTSTRAP_CANONICAL_REMOTE,
    }
    environment = _worker_policy_environment()
    environment["AGENTIC_WORKER_VERIFICATION_IMAGE"] = (
        f"registry.invalid/pilot@sha256:{'0' * 64}"
    )
    with pytest.raises(pilot_worker.WorkerConfigurationError, match="differs from policy"):
        pilot_worker._policy_config(
            evidence,
            policy,
            _worker_identity(),
            environment,
        )


def test_worker_git_credentials_are_reloaded_only_for_exact_remote(tmp_path: Path) -> None:
    token_path = tmp_path / "git-token"
    token_path.write_text("short-lived-installation-token")
    token_path.chmod(0o600)
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, dict(kwargs["env"])))
        return subprocess.CompletedProcess(command, 0, "", "")

    canonical_remote = "https://github.com/ApprovedPilotOwner/example-consumer.git"
    runner = pilot_worker.GitCredentialRunner(
        token_path,
        canonical_remote=canonical_remote,
        run=run,
    )
    fixed_environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    runner(["git", "status"], env=fixed_environment)
    assert "GIT_CONFIG_VALUE_0" not in calls[0][1]

    remote_command = ["git", "fetch", canonical_remote, "main"]
    runner(remote_command, env=fixed_environment)
    remote_environment = calls[1][1]
    assert remote_environment["GIT_CONFIG_NOSYSTEM"] == "1"
    assert remote_environment["GIT_CONFIG_KEY_0"] == (
        "http.https://github.com/.extraHeader"
    )
    assert remote_environment["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
    assert "short-lived-installation-token" not in " ".join(remote_command)

    with pytest.raises(pilot_worker.WorkerConfigurationError, match="not isolated"):
        runner(remote_command, env={**fixed_environment, "GIT_CONFIG_COUNT": "1"})


def test_worker_private_keys_reject_symlinks_and_hard_links(tmp_path: Path) -> None:
    secret = tmp_path / "attestation.key"
    secret.write_bytes(b"a" * 32)
    secret.chmod(0o600)
    assert pilot_worker._read_private_bytes(
        secret,
        label="worker attestation key",
        minimum_bytes=32,
    ) == b"a" * 32

    symlink = tmp_path / "attestation-link.key"
    symlink.symlink_to(secret)
    with pytest.raises(pilot_worker.WorkerConfigurationError, match="opened safely"):
        pilot_worker._read_private_bytes(
            symlink,
            label="worker attestation key",
            minimum_bytes=32,
        )

    hard_link = tmp_path / "attestation-hard-link.key"
    os.link(secret, hard_link)
    with pytest.raises(pilot_worker.WorkerConfigurationError, match="owner-only"):
        pilot_worker._read_private_bytes(
            secret,
            label="worker attestation key",
            minimum_bytes=32,
        )


def test_worker_git_is_absolute_digest_bound_and_nofollow(tmp_path: Path) -> None:
    executable = tmp_path / "reviewed-git"
    shutil.copyfile("/usr/bin/git", executable)
    executable.chmod(0o755)
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()

    assert pilot_worker._require_git_executable(executable, digest) == executable

    symlink = tmp_path / "git-link"
    symlink.symlink_to(executable)
    with pytest.raises(pilot_worker.WorkerConfigurationError):
        pilot_worker._require_git_executable(symlink, digest)

    hard_link = tmp_path / "git-hard-link"
    os.link(executable, hard_link)
    with pytest.raises(pilot_worker.WorkerConfigurationError, match="not trusted"):
        pilot_worker._require_git_executable(executable, digest)

    with pytest.raises(pilot_worker.WorkerConfigurationError, match="differs from policy"):
        pilot_worker._require_git_executable(Path("/usr/bin/git"), "0" * 64)


def test_worker_docker_is_absolute_digest_bound_and_nofollow(tmp_path: Path) -> None:
    executable = tmp_path / "reviewed-docker"
    shutil.copyfile("/usr/bin/git", executable)
    executable.chmod(0o755)
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()

    assert (
        pilot_worker._require_executable(executable, digest, label="Docker")
        == executable
    )
    executable.write_bytes(b"substituted executable")
    executable.chmod(0o755)
    with pytest.raises(
        pilot_worker.WorkerConfigurationError,
        match="Docker executable digest differs from policy",
    ):
        pilot_worker._require_executable(executable, digest, label="Docker")

    symlink = tmp_path / "docker-link"
    symlink.symlink_to(executable)
    with pytest.raises(pilot_worker.WorkerConfigurationError):
        pilot_worker._require_executable(symlink, digest, label="Docker")


def test_worker_remote_strips_only_exact_authenticated_service_bindings() -> None:
    class Remote:
        def __init__(self) -> None:
            self.requests: list[dict[str, Any]] = []

        def capabilities(self) -> dict[str, Any]:
            return {"backend": "remote"}

        def submit_change(self, request: dict[str, Any]) -> dict[str, Any]:
            self.requests.append(request)
            return {"ok": True}

    remote = Remote()
    identity = _worker_identity()
    backend = pilot_worker.ServiceBoundRemoteBackend(
        remote,
        identity,
        "session-1",
    )
    assert backend.capabilities() == {"backend": "remote"}
    assert backend.submit_change(
        {
            "organization_id": pilot_worker.ORGANIZATION_ID,
            "project_id": pilot_worker.PROJECT_ID,
            "human_principal_id": identity.human_principal_id,
            "agent_principal_id": identity.principal_id,
            "delegation_root_id": identity.delegation_root_id,
            "session_id": "session-1",
            "task_id": "task-1",
        }
    ) == {"ok": True}
    assert remote.requests == [{"task_id": "task-1"}]

    with pytest.raises(pilot_worker.WorkerRuntimeError, match="differs"):
        backend.submit_change({"session_id": "another-session", "task_id": "task-1"})
    with pytest.raises(pilot_worker.WorkerRuntimeError, match="unverified"):
        backend.submit_change({"credential_id": "caller-controlled", "task_id": "task-1"})


def test_worker_remote_restart_uses_a_new_binding_idempotency_namespace() -> None:
    epoch = int(datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc).timestamp())
    current_time = datetime.fromtimestamp(epoch, tz=timezone.utc)
    signing_key = b"remote-worker-e2e-signing-key-at-least-32-bytes"
    coordination = InMemoryCoordinationBackend(
        clock=lambda: current_time,
        session_ttl_seconds=300,
    )
    assert coordination.register_repository(
        {
            "request_id": "register-repository",
            "project_id": pilot_worker.PROJECT_ID,
            "canonical_remote": pilot.BOOTSTRAP_CANONICAL_REMOTE,
        }
    )["ok"]
    assert coordination.register_clone(
        {
            "request_id": "register-clone",
            "project_id": pilot_worker.PROJECT_ID,
            "clone_id": "clone-1",
            "worktree_id": "worktree-1",
            "device_id": "device-1",
            "canonical_remote": pilot.BOOTSTRAP_CANONICAL_REMOTE,
        }
    )["ok"]
    assert coordination.register_identity(
        {
            "request_id": "register-identity",
            "agent_principal_id": "worker-1",
            "human_principal_id": "human-1",
            "delegation_root_id": "root-1",
            "device_id": "device-1",
            "credential_id": "credential-1",
            "roles": ["correctness"],
            "project_ids": [pilot_worker.PROJECT_ID],
        }
    )["ok"]

    policy_binding = {
        "organization_id": pilot_worker.ORGANIZATION_ID,
        "project_id": pilot_worker.PROJECT_ID,
        "canonical_remote": pilot.BOOTSTRAP_CANONICAL_REMOTE,
        "git_host_repository_id": pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
        "service_identity": pilot.EXPECTED_SERVICE_IDENTITY,
        "target_branch": pilot_worker.TARGET_BRANCH,
        "policy_version": "2026-08-21.1",
        "policy_commit": "a" * 40,
        "policy_hash": "b" * 64,
    }
    assert set(policy_binding) == POLICY_BINDING_FIELDS
    policy_evidence = {
        **policy_binding,
        "active": True,
        "protected_branch_verified": True,
        "registration_matches": True,
        "verified_at": epoch,
        "expires_at": epoch + 300,
    }
    application = CoordinationASGIApp(
        coordination,
        CredentialVerifier(signing_key, clock=lambda: epoch),
        organization_id=pilot_worker.ORGANIZATION_ID,
        project_id=pilot_worker.PROJECT_ID,
        policy_binding=policy_binding,
        policy_evidence_resolver=lambda: policy_evidence,
        clock=lambda: epoch,
    )

    class ASGITransport:
        def send(self, request: HTTPRequest) -> HTTPResponse:
            async def invoke() -> HTTPResponse:
                incoming = [
                    {
                        "type": "http.request",
                        "body": request.body or b"",
                        "more_body": False,
                    }
                ]
                outgoing: list[dict[str, Any]] = []

                async def receive() -> dict[str, Any]:
                    return incoming.pop(0)

                async def send(message: dict[str, Any]) -> None:
                    outgoing.append(message)

                await application(
                    {
                        "type": "http",
                        "asgi": {"version": "3.0"},
                        "method": request.method,
                        "path": urlsplit(request.url).path,
                        "query_string": b"",
                        "headers": [
                            (name.lower().encode(), value.encode())
                            for name, value in request.headers.items()
                        ],
                    },
                    receive,
                    send,
                )
                start, body = outgoing
                return HTTPResponse(
                    status=start["status"],
                    headers={
                        name.decode(): value.decode() for name, value in start["headers"]
                    },
                    body=body["body"],
                )

            return asyncio.run(invoke())

    issuer = CredentialIssuer(signing_key, clock=lambda: epoch)
    identity = _worker_identity()

    def remote(session_id: str) -> tuple[RemoteCoordinationBackend, str]:
        token = issuer.issue(
            organization_id=pilot_worker.ORGANIZATION_ID,
            project_id=pilot_worker.PROJECT_ID,
            human_principal_id=identity.human_principal_id,
            agent_principal_id=identity.principal_id,
            delegation_root_id=identity.delegation_root_id,
            session_id=session_id,
            credential_id="credential-1",
            roles=[identity.role],
            ttl_seconds=300,
        )
        backend = RemoteCoordinationBackend(
            "https://coordination.example",
            lambda: BearerCredential(token, epoch + 300),
            transport=ASGITransport(),
            clock=lambda: epoch,
        )
        return backend, token

    first_remote, first_token = remote("session-1")
    first_start_id = pilot_worker._start_session_request_id(identity.principal_id, first_token)
    first_start = first_remote.start_session(
        {
            "request_id": first_start_id,
            "idempotency_key": first_start_id,
            "clone_id": identity.clone_id,
            "worktree_id": identity.worktree_id,
            "roles": [identity.role],
            "runtime": identity.runtime,
            "model": identity.model,
        }
    )
    first_session, first_credential = pilot_worker._successful_session(first_start, identity)
    first_bound = pilot_worker.ServiceBoundRemoteBackend(
        first_remote,
        identity,
        first_session,
    )
    first_factory = pilot_worker._binding_request_id_factory(
        first_session,
        first_credential,
    )
    shared_subject = "assignment-1"
    first_request_id = first_factory("assignment_accept", shared_subject)
    assert first_bound.heartbeat(
        {
            "session_id": first_session,
            "request_id": first_request_id,
            "idempotency_key": first_request_id,
        }
    )["ok"]
    assert first_bound.stop_session(
        {
            "session_id": first_session,
            "request_id": "stop-session-1",
            "idempotency_key": "stop-session-1",
        }
    )["ok"]

    replayed_start = first_remote.start_session(
        {
            "request_id": first_start_id,
            "idempotency_key": first_start_id,
            "clone_id": identity.clone_id,
            "worktree_id": identity.worktree_id,
            "roles": [identity.role],
            "runtime": identity.runtime,
            "model": identity.model,
        }
    )
    replayed_session, _ = pilot_worker._successful_session(replayed_start, identity)
    with pytest.raises(pilot_worker.WorkerConfigurationError, match="not live"):
        pilot_worker._confirm_live_session(first_bound, replayed_session)

    second_remote, second_token = remote("session-2")
    second_start_id = pilot_worker._start_session_request_id(identity.principal_id, second_token)
    assert second_start_id != first_start_id
    second_start = second_remote.start_session(
        {
            "request_id": second_start_id,
            "idempotency_key": second_start_id,
            "clone_id": identity.clone_id,
            "worktree_id": identity.worktree_id,
            "roles": [identity.role],
            "runtime": identity.runtime,
            "model": identity.model,
        }
    )
    second_session, second_credential = pilot_worker._successful_session(second_start, identity)
    second_bound = pilot_worker.ServiceBoundRemoteBackend(
        second_remote,
        identity,
        second_session,
    )
    pilot_worker._confirm_live_session(second_bound, second_session)
    with pytest.raises(RemoteAPIError) as reused:
        second_bound.heartbeat(
            {
                "session_id": second_session,
                "request_id": first_request_id,
                "idempotency_key": first_request_id,
            }
        )
    assert reused.value.code == "idempotency_conflict"

    second_request_id = pilot_worker._binding_request_id_factory(
        second_session,
        second_credential,
    )("assignment_accept", shared_subject)
    assert second_request_id != first_request_id
    assert second_bound.heartbeat(
        {
            "session_id": second_session,
            "request_id": second_request_id,
            "idempotency_key": second_request_id,
        }
    )["ok"]


def test_production_worker_never_uses_the_subprocess_model_adapter() -> None:
    source = WORKER_PATH.read_text()
    assert "DirectModelJSONAdapter" in source
    assert "FsyncJSONLUsageSink" in source
    assert "FreshProcessJSONAdapter" not in source


@pytest.mark.parametrize(
    ("name", "matcher"),
    [
        ("codex-hooks.example.json", "*"),
        ("claude-settings.example.json", "*"),
    ],
)
def test_operator_prewrite_hook_is_external_pinned_and_synchronous(
    name: str,
    matcher: str,
) -> None:
    model = json.loads((ROOT / "deploy" / "hooks" / name).read_text())
    registration = model["hooks"]["PreToolUse"]
    assert len(registration) == 1
    assert registration[0]["matcher"] == matcher
    hooks = registration[0]["hooks"]
    assert len(hooks) == 1
    hook = hooks[0]
    assert hook["type"] == "command"
    assert hook["timeout"] >= 25
    command = hook["command"]
    assert command.startswith("/absolute/reviewed-runtime/local/bin/python3.12 -I -S -B ")
    assert " --install-profile coordination " in command
    assert " agentic-task -- governance pre-write-hook" in command
    assert "/agentic_task/verified_toolchain.py " in command
    assert " --git /absolute/reviewed-runtime/bin/git " in command
    assert " --active-binding-file " in command
    assert " --governance-session-id REPLACE_WITH_SESSION_ID " in command
    assert " --governance-task-id REPLACE_WITH_TASK_ID " in command
    assert " --governance-fencing-token 1 " in command
    assert "agentic-prewrite-adapter" not in command
    assert "/bin/agentic-task" not in command
    assert "$" not in command
    assert "deploy/hooks" not in command
    assert "scripts/" not in command

    instructions = (ROOT / "deploy" / "hooks" / "README.md").read_text()
    for boundary in (
        "example-consumer worktree",
        "Hook disabling",
        "bypass-hook trust",
        "mutation-capable",
        "permissionDecision: deny",
    ):
        assert boundary in instructions


def test_obsolete_prewrite_adapter_is_a_non_executable_refusal_shim(
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = HOOK_ADAPTER_PATH.read_text(encoding="utf-8")
    assert not source.startswith("#!")
    assert "execve" not in source
    assert "PATH" not in source
    assert "os.exec" not in source
    assert "/bin/agentic-task" not in source

    assert hook_adapter.main() == 0
    response = json.loads(capsys.readouterr().out)
    assert response["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "obsolete repository hook adapter" in response["hookSpecificOutput"][
        "permissionDecisionReason"
    ]


def test_active_binding_example_documents_the_exact_signed_receipt_schema() -> None:
    example = json.loads(
        (ROOT / "deploy" / "hooks" / "active-binding.example.json").read_text(
            encoding="utf-8"
        )
    )
    assert set(example) == ACTIVE_BINDING_RECEIPT_FIELDS
    assert "agentic_task_executable" not in example
    assert example["active_binding_signature_algorithm"] == "hmac-sha256-v1"


def test_registration_template_is_exactly_one_disabled_pilot() -> None:
    path = ROOT / "deploy" / "registrations" / "example-consumer-pilot.json"
    registration = pilot.load_registration(path)
    assert registration["project_id"] == "example-consumer-pilot"
    assert registration["canonical_remote"] == ("https://github.com/TobiasEdman/example-consumer.git")
    assert registration["git_host_repository_id"] == "1000000001"
    assert registration["target_branch"] == "main"
    assert registration["enabled"] is False
    assert registration["active_policy_commit"] is None
    assert registration["active_policy_hash"] is None


def test_registration_template_cannot_be_locally_flipped_active(tmp_path: Path) -> None:
    source = json.loads(
        (ROOT / "deploy" / "registrations" / "example-consumer-pilot.json").read_text()
    )
    source["enabled"] = True
    path = tmp_path / "registration.json"
    path.write_text(json.dumps(source))
    with pytest.raises(pilot.ConfigurationError, match="disabled example-consumer"):
        pilot.load_registration(path)


def test_policy_evidence_requires_database_and_protected_bundle(tmp_path: Path) -> None:
    inactive_path = ROOT / "deploy" / "protected-policy-bundle.inactive.json"
    key = b"policy-evidence-key-with-at-least-thirty-two-bytes"
    now = int(datetime(2026, 8, 21, 12, 1, tzinfo=timezone.utc).timestamp())
    evidence, policy = pilot.derive_policy_evidence(
        inactive_path, _database_registration(), key, clock=lambda: now
    )
    assert policy is None
    assert set(evidence) == POLICY_EVIDENCE_FIELDS
    assert evidence["git_host_repository_id"] == pilot.EXPECTED_GIT_HOST_REPOSITORY_ID
    assert evidence["active"] is False
    assert evidence["protected_branch_verified"] is False
    assert evidence["registration_matches"] is False

    with pytest.raises(pilot.ConfigurationError, match="lacks protected-branch"):
        pilot.derive_policy_evidence(
            inactive_path, _database_registration(enabled=True), key, clock=lambda: now
        )

    policy_value = _policy()
    commit = "a" * 40
    bundle = _signed_bundle(policy_value, key, commit=commit)
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(bundle))
    registration = _database_registration(enabled=True)
    registration.update(
        {
            "active_policy_commit": commit,
            "active_policy_hash": pilot._canonical_hash(policy_value),
            "policy_version": policy_value["policy_version"],
        }
    )
    evidence, loaded = pilot.derive_policy_evidence(
        bundle_path,
        registration,
        key,
        clock=lambda: now,
        expected_integration_app_id=4242,
    )
    assert loaded == policy_value
    assert set(evidence) == POLICY_EVIDENCE_FIELDS
    assert evidence["active"] is True
    assert evidence["protected_branch_verified"] is True
    assert evidence["registration_matches"] is True

    bundle["policy"]["policy_version"] = "tampered"
    bundle_path.write_text(json.dumps(bundle))
    with pytest.raises(pilot.ConfigurationError, match="signature"):
        pilot.derive_policy_evidence(bundle_path, registration, key, clock=lambda: now)

    incomplete = _signed_bundle(policy_value, key, commit=commit)
    incomplete["verification"]["protection"].pop("deletions_blocked")
    unsigned = {name: value for name, value in incomplete.items() if name != "signature"}
    incomplete["signature"] = policy_verifier.sign_bundle(unsigned, key)
    bundle_path.write_text(json.dumps(incomplete))
    with pytest.raises(pilot.ConfigurationError, match="did not satisfy"):
        pilot.derive_policy_evidence(bundle_path, registration, key, clock=lambda: now)


def test_policy_evidence_follows_only_the_db_bound_immutable_repository(tmp_path: Path) -> None:
    key = b"policy-evidence-key-with-at-least-thirty-two-bytes"
    now = int(datetime(2026, 8, 21, 12, 1, tzinfo=timezone.utc).timestamp())
    remote = "https://github.com/ApprovedPilotOwner/example-consumer.git"
    policy_value = _policy(remote)
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(_signed_bundle(policy_value, key)))
    registration = _database_registration(enabled=True, canonical_remote=remote)
    registration.update(
        {
            "active_policy_commit": "a" * 40,
            "active_policy_hash": pilot._canonical_hash(policy_value),
            "policy_version": policy_value["policy_version"],
        }
    )

    evidence, loaded = pilot.derive_policy_evidence(
        bundle_path,
        registration,
        key,
        clock=lambda: now,
        expected_integration_app_id=4242,
    )
    assert loaded == policy_value
    assert evidence["canonical_remote"] == remote

    bundle_path.write_text(json.dumps(_signed_bundle(_policy(), key)))
    with pytest.raises(pilot.ConfigurationError, match="canonical remote"):
        pilot.derive_policy_evidence(bundle_path, registration, key, clock=lambda: now)


def test_policy_resolver_rechecks_db_and_bundle_and_fails_closed(tmp_path: Path) -> None:
    key = b"policy-evidence-key-with-at-least-thirty-two-bytes"
    now = int(datetime(2026, 8, 21, 12, 1, tzinfo=timezone.utc).timestamp())
    policy_value = _policy()
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(_signed_bundle(policy_value, key)))
    registration = _database_registration(enabled=True)
    registration.update(
        {
            "active_policy_commit": "a" * 40,
            "active_policy_hash": pilot._canonical_hash(policy_value),
            "policy_version": policy_value["policy_version"],
        }
    )

    class Store:
        calls = 0

        def registered_repository(self, project_id: str) -> dict[str, Any]:
            assert project_id == pilot.EXPECTED_PROJECT_ID
            self.calls += 1
            return dict(registration)

    store = Store()
    resolve = pilot.policy_evidence_resolver(
        store,
        bundle_path,
        key,
        clock=lambda: now,
        expected_integration_app_id=4242,
        allow_active=True,
    )
    assert resolve()["active"] is True
    registration["enabled"] = False
    assert resolve()["active"] is False
    registration["enabled"] = True
    registration["emergency_stopped_at"] = datetime.now(timezone.utc)
    assert resolve()["active"] is False
    registration["emergency_stopped_at"] = None
    registration["active_policy_hash"] = "f" * 64
    with pytest.raises(pilot.ConfigurationError, match="does not match"):
        resolve()
    assert store.calls == 5  # Initial read freezes the exact current owner binding.

    registration["active_policy_hash"] = pilot._canonical_hash(policy_value)
    stale = now + pilot.MAX_POLICY_EVIDENCE_TTL_SECONDS
    with pytest.raises(pilot.ConfigurationError, match="stale or expired"):
        pilot.derive_policy_evidence(bundle_path, registration, key, clock=lambda: stale)


def test_inactive_process_cannot_hot_activate_without_git_host_gateway(tmp_path: Path) -> None:
    key = b"policy-evidence-key-with-at-least-thirty-two-bytes"
    now = int(datetime(2026, 8, 21, 12, 1, tzinfo=timezone.utc).timestamp())
    policy_value = _policy()
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(_signed_bundle(policy_value, key)))
    registration = _database_registration(enabled=False)
    registration.update(
        {
            "active_policy_commit": "a" * 40,
            "active_policy_hash": pilot._canonical_hash(policy_value),
            "policy_version": policy_value["policy_version"],
        }
    )

    class Store:
        def registered_repository(self, project_id: str) -> dict[str, Any]:
            return dict(registration)

    resolve = pilot.policy_evidence_resolver(
        Store(), bundle_path, key, clock=lambda: now, allow_active=False
    )
    assert resolve()["active"] is False
    registration["enabled"] = True
    with pytest.raises(pilot.ConfigurationError, match="requires a restart"):
        resolve()


def test_github_policy_verifier_uses_immutable_ref_and_rechecks_head() -> None:
    repository = "ApprovedPilotOwner/example-consumer"
    policy = _policy("https://github.com/ApprovedPilotOwner/example-consumer.git")
    commit = "a" * 40
    blob_sha = "b" * 40
    protection = {
        "required_status_checks": {
            "strict": True,
            "contexts": [],
            "checks": [
                {"context": "lint", "app_id": 15368},
                {"context": "project-build", "app_id": 15368},
                {"context": "project-check", "app_id": 15368},
                {"context": "agent-governance/quorum", "app_id": 4242},
            ],
        },
        "required_pull_request_reviews": None,
        "restrictions": {
            "users": [],
            "teams": [],
            "apps": [{"slug": "example-consumer-governance", "id": 4242}],
        },
        "enforce_admins": {"enabled": True},
        "allow_force_pushes": {"enabled": False},
        "allow_deletions": {"enabled": False},
    }
    calls: list[str] = []

    def gh_json(endpoint: str) -> dict[str, Any]:
        calls.append(endpoint)
        if endpoint == f"repos/{repository}":
            return {
                "id": 1000000001,
                "full_name": repository,
                "private": True,
                "default_branch": "main",
                "owner": {"type": "Organization"},
            }
        if endpoint == f"repos/{repository}/branches/main":
            return {"protected": True, "commit": {"sha": commit}}
        if endpoint.endswith("/branches/main/protection"):
            return protection
        if endpoint.endswith(f"agent-governance.json?ref={commit}"):
            return {
                "encoding": "base64",
                "content": base64.b64encode(json.dumps(policy).encode()).decode(),
                "sha": blob_sha,
            }
        raise AssertionError(endpoint)

    key = b"dedicated-policy-evidence-key-at-least-32-bytes"
    bundle = policy_verifier.build_signed_bundle(
        key,
        integration_app_id=4242,
        repository=repository,
        gh_json=gh_json,
        now=lambda: datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc),
    )
    assert calls.count(f"repos/{repository}/branches/main") == 2
    assert f"?ref={commit}" in calls[3]
    assert bundle["policy_commit"] == commit
    assert bundle["canonical_remote"] == policy["repository"]["canonical_remote"]
    assert bundle["verification"]["repository_full_name"] == repository
    assert bundle["verification"]["branch_protected"] is True
    assert bundle["verification"]["protection"]["integration_app_only"] is True
    assert bundle["verification"]["protection"]["pull_request_review_gate_absent"] is True
    assert pilot._valid_policy_evidence_signature(bundle, key)


def test_github_policy_verifier_rejects_conflicting_pull_request_gate() -> None:
    protection = {
        "required_status_checks": {
            "strict": True,
            "contexts": [],
            "checks": [
                {"context": "lint", "app_id": 15368},
                {"context": "project-build", "app_id": 15368},
                {"context": "project-check", "app_id": 15368},
                {"context": "agent-governance/quorum", "app_id": 4242},
            ],
        },
        "required_pull_request_reviews": {"required_approving_review_count": 1},
        "restrictions": {
            "users": [],
            "teams": [],
            "apps": [{"slug": "example-consumer-governance", "id": 4242}],
        },
        "enforce_admins": {"enabled": True},
        "allow_force_pushes": {"enabled": False},
        "allow_deletions": {"enabled": False},
    }

    with pytest.raises(policy_verifier.VerificationError, match="pilot baseline"):
        policy_verifier._verify_protection(protection, integration_app_id=4242)


def test_github_policy_verifier_rejects_name_only_or_wrong_app_checks() -> None:
    baseline = {
        "required_pull_request_reviews": None,
        "restrictions": {
            "users": [],
            "teams": [],
            "apps": [{"slug": "example-consumer-governance", "id": 4242}],
        },
        "enforce_admins": {"enabled": True},
        "allow_force_pushes": {"enabled": False},
        "allow_deletions": {"enabled": False},
    }
    name_only = {
        **baseline,
        "required_status_checks": {
            "strict": True,
            "contexts": ["lint", "project-build", "project-check", "agent-governance/quorum"],
            "checks": [],
        },
    }
    with pytest.raises(policy_verifier.VerificationError, match="pilot baseline"):
        policy_verifier._verify_protection(name_only, integration_app_id=4242)

    wrong_app = {
        **baseline,
        "required_status_checks": {
            "strict": True,
            "contexts": [],
            "checks": [
                {"context": "lint", "app_id": 999},
                {"context": "project-build", "app_id": 15368},
                {"context": "project-check", "app_id": 15368},
                {"context": "agent-governance/quorum", "app_id": 4242},
            ],
        },
    }
    with pytest.raises(policy_verifier.VerificationError, match="pilot baseline"):
        policy_verifier._verify_protection(wrong_app, integration_app_id=4242)


def test_github_policy_verifier_rejects_personal_repository_before_branch_lookup() -> None:
    calls: list[str] = []

    def gh_json(endpoint: str) -> dict[str, Any]:
        calls.append(endpoint)
        return {
            "id": 1000000001,
            "full_name": "TobiasEdman/example-consumer",
            "private": True,
            "default_branch": "main",
            "owner": {"type": "User"},
        }

    with pytest.raises(policy_verifier.VerificationError, match="organization-owned"):
        policy_verifier.build_signed_bundle(
            b"policy-evidence-key-with-32-byte-minimum",
            gh_json=gh_json,
            integration_app_id=4242,
            repository="TobiasEdman/example-consumer",
        )
    assert calls == ["repos/TobiasEdman/example-consumer"]


def test_policy_verifier_reads_only_external_owner_private_regular_key(
    tmp_path: Path,
) -> None:
    trust_root = tmp_path / "trust"
    trust_root.mkdir(mode=0o700)
    key = trust_root / "policy-key"
    key.write_bytes(b"policy-evidence-key-with-at-least-thirty-two-bytes")
    key.chmod(0o600)
    descriptor = policy_verifier._open_private_root(
        trust_root, label="policy trust root"
    )
    try:
        assert policy_verifier._read_private_child(
            trust_root,
            descriptor,
            key,
            label="policy-evidence key",
            minimum_bytes=32,
        ).startswith(b"policy-evidence")
    finally:
        os.close(descriptor)

    key.chmod(0o640)
    descriptor = policy_verifier._open_private_root(
        trust_root, label="policy trust root"
    )
    try:
        with pytest.raises(policy_verifier.VerificationError, match="owner-only"):
            policy_verifier._read_private_child(
                trust_root,
                descriptor,
                key,
                label="policy-evidence key",
                minimum_bytes=32,
            )
    finally:
        os.close(descriptor)

    link = trust_root / "policy-key-link"
    link.symlink_to(key)
    descriptor = policy_verifier._open_private_root(
        trust_root, label="policy trust root"
    )
    try:
        with pytest.raises(policy_verifier.VerificationError, match="opened safely"):
            policy_verifier._read_private_child(
                trust_root,
                descriptor,
                link,
                label="policy-evidence key",
                minimum_bytes=32,
            )
    finally:
        os.close(descriptor)


def test_policy_verifier_output_rejects_symlink_and_hardlink_targets(
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "output"
    output_root.mkdir(mode=0o700)
    outside = tmp_path / "outside.json"
    outside.write_text("outside")
    output = output_root / "policy.json"
    output.symlink_to(outside)
    descriptor = policy_verifier._open_private_root(
        output_root, label="policy output root"
    )
    try:
        with pytest.raises(
            policy_verifier.VerificationError,
            match="existing output could not be opened safely",
        ):
            policy_verifier._write_bundle_at(
                output_root,
                descriptor,
                output,
                {"policy": "trusted"},
                replace=True,
            )
    finally:
        os.close(descriptor)
    assert outside.read_text() == "outside"

    output.unlink()
    source = tmp_path / "hardlink-source.json"
    source.write_text("outside")
    os.link(source, output)
    descriptor = policy_verifier._open_private_root(
        output_root, label="policy output root"
    )
    try:
        with pytest.raises(
            policy_verifier.VerificationError,
            match="existing output is not a private regular file",
        ):
            policy_verifier._write_bundle_at(
                output_root,
                descriptor,
                output,
                {"policy": "trusted"},
                replace=True,
            )
    finally:
        os.close(descriptor)
    assert source.read_text() == "outside"


def test_policy_verifier_output_root_swap_cannot_redirect_write(tmp_path: Path) -> None:
    output_root = tmp_path / "output"
    output_root.mkdir(mode=0o700)
    descriptor = policy_verifier._open_private_root(
        output_root, label="policy output root"
    )
    held_root = tmp_path / "held-output"
    outside_root = tmp_path / "outside"
    try:
        output_root.rename(held_root)
        outside_root.mkdir(mode=0o700)
        output_root.symlink_to(outside_root, target_is_directory=True)
        policy_verifier._write_bundle_at(
            output_root,
            descriptor,
            output_root / "policy.json",
            {"policy": "trusted"},
            replace=False,
        )
    finally:
        os.close(descriptor)

    assert json.loads((held_root / "policy.json").read_text()) == {
        "policy": "trusted"
    }
    assert not (outside_root / "policy.json").exists()


def test_policy_verifier_replacement_requires_exact_old_digest(tmp_path: Path) -> None:
    output_root = tmp_path / "output"
    output_root.mkdir(mode=0o700)
    output = output_root / "policy.json"
    output.write_bytes(b'{"old":true}\n')
    output.chmod(0o600)
    expected = hashlib.sha256(output.read_bytes()).hexdigest()
    descriptor = policy_verifier._open_private_root(
        output_root, label="policy output root"
    )
    try:
        with pytest.raises(
            policy_verifier.VerificationError, match="SHA-256 changed"
        ):
            policy_verifier._write_bundle_at(
                output_root,
                descriptor,
                output,
                {"policy": "new"},
                replace=False,
                replace_if_sha256="0" * 64,
            )
        assert output.read_bytes() == b'{"old":true}\n'
        policy_verifier._write_bundle_at(
            output_root,
            descriptor,
            output,
            {"policy": "new"},
            replace=False,
            replace_if_sha256=expected,
        )
    finally:
        os.close(descriptor)
    assert json.loads(output.read_text()) == {"policy": "new"}


def test_repository_policy_verifier_shim_refuses_before_reading_secrets(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "fake-gh-ran"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(f"#!/bin/sh\ntouch {marker}\n")
    fake_gh.chmod(0o755)

    completed = subprocess.run(
        [sys.executable, str(ROOT / "deploy" / "verify_protected_policy.py")],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": str(fake_bin)},
    )

    assert completed.returncode == 2
    assert "refused" in completed.stderr
    assert not marker.exists()


def test_worker_catalog_is_empty_and_project_scoped() -> None:
    catalog = pilot.load_worker_catalog(
        ROOT / "deploy" / "worker-catalog.empty.json",
        canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
    )
    assert catalog.clones == ()
    assert catalog.workers == ()
    assert catalog.principals == {}
    example = pilot.load_worker_catalog(
        ROOT / "deploy" / "worker-catalog.example.json",
        canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
    )
    assert len(example.clones) == 1
    assert len(example.workers) == 1
    assert example.workers[0].roles == frozenset({Role.CORRECTNESS})
    assert example.coordination_identities == ()
    assert "session_id" not in example.principal_records[0]
    assert "credential_id" not in example.principal_records[0]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("vendor", "anthropic"),
        ("runtime", "claude"),
        ("model_family", "anthropic-claude"),
        ("runtime", "invented-runtime"),
    ],
)
def test_worker_catalog_rejects_forged_vendor_provenance(
    tmp_path: Path, field: str, value: str
) -> None:
    catalog = json.loads((ROOT / "deploy" / "worker-catalog.example.json").read_text())
    catalog["principals"][0][field] = value
    path = tmp_path / "forged-worker-catalog.json"
    path.write_text(json.dumps(catalog))
    with pytest.raises(pilot.ConfigurationError, match="vendor provenance"):
        pilot.load_worker_catalog(path, canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE)


def test_active_catalog_requires_exact_constitutional_audit() -> None:
    catalog = pilot.load_worker_catalog(
        ROOT / "deploy" / "worker-catalog.empty.json",
        canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
    )

    class Cursor:
        def __init__(self, catalog_hash: str) -> None:
            self.catalog_hash = catalog_hash

        def execute(self, query: str, params: tuple[str, ...]) -> None:
            if "pg_advisory_xact_lock" in query:
                assert params == (f"provision:{pilot.EXPECTED_PROJECT_ID}",)
                return
            assert "pilot.identity_provisioned" in query
            assert params == (pilot.EXPECTED_PROJECT_ID,)

        def fetchone(self) -> tuple[str, dict[str, str]]:
            return (
                pilot.EXPECTED_ORGANIZATION_ID,
                {"worker_catalog_hash": self.catalog_hash},
            )

    class Store:
        def __init__(self, catalog_hash: str) -> None:
            self.catalog_hash = catalog_hash

        @contextmanager
        def transaction(self) -> Any:
            yield Cursor(self.catalog_hash)

    pilot.require_provisioned_catalog(Store(catalog.raw_hash), catalog)
    with pytest.raises(pilot.ConfigurationError, match="constitutional provisioning"):
        pilot.require_provisioned_catalog(Store("f" * 64), catalog)


def test_active_catalog_principal_must_match_database_chain() -> None:
    record = json.loads((ROOT / "deploy" / "worker-catalog.example.json").read_text())[
        "principals"
    ][0]
    credential_id = "current-base-credential"
    session_id = "current-live-session"
    scope = {
        "organization_id": pilot.EXPECTED_ORGANIZATION_ID,
        "project_id": pilot.EXPECTED_PROJECT_ID,
        "human_principal_id": record["human_principal_id"],
        "agent_principal_id": record["agent_principal_id"],
        "delegation_root_id": record["delegation_root_id"],
        "session_id": session_id,
        "credential_id": credential_id,
        "roles": record["roles"],
    }
    principal_row = (
        pilot.EXPECTED_ORGANIZATION_ID,
        record["human_principal_id"],
        record["device_id"],
        record["delegation_root_id"],
        None,
        record["runtime"],
        record["model_family"],
        True,
        None,
        None,
        credential_id,
        record["human_principal_id"],
        pilot.EXPECTED_PROJECT_ID,
        record["delegation_root_id"],
        session_id,
        record["roles"],
        pilot._canonical_hash(scope),
        None,
        True,
        pilot.EXPECTED_PROJECT_ID,
        record["clone_id"],
        record["agent_principal_id"],
        credential_id,
        record["runtime"],
        record["model"],
        record["roles"],
        None,
    )
    worker_row = (
        pilot.EXPECTED_PROJECT_ID,
        record["agent_principal_id"],
        record["device_id"],
        record["runtime"],
        record["model"],
        record["model_family"],
        record["worker_roles"],
        record["model_family_verified"],
        record["available"],
    )

    class Cursor:
        def __init__(
            self,
            principal_rows: list[tuple[Any, ...]],
            worker: tuple[Any, ...] | None,
        ) -> None:
            self.principal_rows = principal_rows
            self.worker = worker
            self.worker_query = False

        def execute(self, query: str, params: tuple[Any, ...]) -> None:
            assert params
            self.worker_query = "FROM worker_registrations" in query

        def fetchall(self) -> list[tuple[Any, ...]]:
            assert not self.worker_query
            return self.principal_rows

        def fetchone(self) -> tuple[Any, ...] | None:
            assert self.worker_query
            return self.worker

    identity = pilot._require_catalog_principal_row(Cursor([principal_row], worker_row), record)
    assert identity["credential_id"] == credential_id
    tampered = (*principal_row[:6], "untrusted-model-family", *principal_row[7:])
    with pytest.raises(pilot.ConfigurationError, match="principal differs"):
        pilot._require_catalog_principal_row(Cursor([tampered], worker_row), record)


def test_governance_backend_factory_round_trips_complete_state() -> None:
    catalog = pilot.load_worker_catalog(
        ROOT / "deploy" / "worker-catalog.empty.json",
        canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
    )
    merge_gateway = object()
    worker_attestation_verifier = object()
    factory = pilot.GovernanceBackendFactory(
        catalog,
        b"selection-secret-with-32-byte-minimum",
        git_host_gateway=merge_gateway,
        monitor_signal_gateway=merge_gateway,
        worker_attestation_verifier=worker_attestation_verifier,
        canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
    )
    original = factory.create()
    state = original.export_state()
    assert state["assignment_credentials"] == {}
    restored = factory.restore(state)
    assert restored.capabilities()["backend"] == "governance_in_memory"
    assert restored.capabilities()["features"]["git_host_merge_gateway"] is True
    assert restored.capabilities()["features"]["signed_worker_attestations"] is True
    assert restored.capabilities()["features"]["trusted_monitor_signals"] is True
    assert restored.export_state() == original.export_state()


def test_worker_attestation_verifier_is_exactly_policy_pinned() -> None:
    key = b"worker-attestation-key-distinct-and-at-least-32-bytes"
    policy = _policy()
    environment = {
        "AGENTIC_WORKER_ATTESTATION_PRODUCER_ID": "pilot-isolated-runner-v1",
        "AGENTIC_WORKER_VERIFICATION_IMAGE": f"registry.invalid/pilot@sha256:{'1' * 64}",
        "AGENTIC_WORKER_VERIFICATION_COMMAND_JSON": '["pytest","-q"]',
    }
    verifier = pilot.build_worker_attestation_verifier(environment, policy, key)
    assert verifier.producer_id == "pilot-isolated-runner-v1"
    assert verifier.image_digest == f"sha256:{'1' * 64}"
    assert verifier.command_sha256 == pilot._canonical_hash(["pytest", "-q"])

    policy["worker_attestation"]["image_digest"] = "sha256:" + "0" * 64
    with pytest.raises(pilot.ConfigurationError, match="placeholders"):
        pilot.build_worker_attestation_verifier(environment, policy, key)


def _service_claim_authority(
    *, task_id: str, handoff_commit_sha: str = "c" * 40
) -> dict[str, object]:
    return {
        "schema_version": "1",
        "authority": "service-database",
        "project_id": pilot.EXPECTED_PROJECT_ID,
        "task_id": task_id,
        "claim_id": "claim-00000001",
        "claim_version": "fencing:1",
        "fencing_token": 1,
        "lease_expires_at": "2026-08-21T12:30:00Z",
        "handoff_id": "handoff-00000001",
        "handoff_commit_sha": handoff_commit_sha,
        "handoff_paths_sha256": "1" * 64,
        "status": "handed_off",
        "agent_principal_id": "agent-proposer",
        "session_id": "session-proposer",
        "runtime": "codex",
        "vendor": "openai",
        "claimed_at": "2026-08-21T12:00:00Z",
    }


class _PhaseAGitHubAppSender:
    """Stateful HTTPS fake for the real App transport and integration stack."""

    base_sha = "d" * 40
    head_sha = "c" * 40
    merge_sha = "e" * 40
    tree_sha = "f" * 40
    implementation_head_sha = "6" * 40
    task_id = "0012"
    task_path = f".agents/tasks/{task_id}.json"
    goal = {
        "schema_version": "1",
        "objective": "Establish the bounded controller task.",
        "scope": [".agents/tasks/0012.json", "src/controller.py"],
        "acceptance_criteria": ["Required checks pass."],
        "non_goals": ["No unrelated changes."],
        "constraints": ["No destructive operation."],
    }

    def __init__(self) -> None:
        self.target_sha = self.base_sha
        self.staging_sha: str | None = None
        self.calls: list[tuple[str, str]] = []
        self.phase_b = False

    def begin_phase_b(self) -> None:
        assert self.target_sha == self.merge_sha
        self.phase_b = True

    def _task(self, *, claimed: bool) -> dict[str, object]:
        task: dict[str, object] = {
            "id": self.task_id,
            "subject": "Establish the bounded controller task",
            "status": "claimed" if claimed else "pending",
            "created_at": "2026-08-21T12:00:00Z",
            "updated_at": "2026-08-21T12:01:00Z" if claimed else "2026-08-21T12:00:00Z",
            "goal": self.goal,
            "goal_sha256": goal_digest(self.goal),
        }
        if claimed:
            task.update(
                {
                    "claimed_by": "agent-proposer",
                    "runtime": "codex",
                    "claimed_at": "2026-08-21T12:00:00Z",
                    "completed_at": None,
                    "writer_goal_acknowledgement": {
                        "agent_id": "agent-proposer",
                        "runtime": "codex",
                        "vendor": "openai",
                        "goal_sha256": goal_digest(self.goal),
                        "acknowledged_at": "2026-08-21T12:00:00Z",
                    },
                }
            )
        return task

    @staticmethod
    def _response(url: str, payload: object, *, status: int = 200) -> GitHubHTTPResponse:
        return GitHubHTTPResponse(
            status=status,
            headers={},
            body=json.dumps(payload).encode(),
            url=url,
        )

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
        max_response_bytes: int,
    ) -> GitHubHTTPResponse:
        del headers, timeout, max_response_bytes
        self.calls.append((method, url))
        if url.endswith("/app/installations/23/access_tokens"):
            return self._response(
                url,
                {
                    "token": "phase-a-installation-token",
                    "expires_at": "2026-08-21T13:00:00Z",
                    "permissions": {
                        "checks": "write",
                        "contents": "write",
                        "metadata": "read",
                        "pull_requests": "read",
                        "statuses": "write",
                    },
                    "repositories": [
                        {
                            "id": int(pilot.EXPECTED_GIT_HOST_REPOSITORY_ID),
                            "node_id": "R_phase_a_repository",
                            "name": "example-consumer",
                        }
                    ],
                    "repository_selection": "selected",
                },
                status=201,
            )
        payload = json.loads(body) if body is not None else None
        if url.endswith("/graphql"):
            assert isinstance(payload, dict)
            query = str(payload.get("query", ""))
            if "mutation AgenticUpdateRef" in query:
                update = payload["variables"]["input"]
                ref_update = update["refUpdates"][0]
                assert ref_update["beforeOid"] == self.target_sha == self.base_sha
                assert ref_update["afterOid"] == self.merge_sha
                self.target_sha = self.merge_sha
                return self._response(
                    url,
                    {
                        "data": {
                            "updateRefs": {
                                "clientMutationId": update["clientMutationId"]
                            }
                        }
                    },
                )
            return self._response(
                url,
                {
                    "data": {
                        "repository": {
                            "databaseId": int(pilot.EXPECTED_GIT_HOST_REPOSITORY_ID),
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": False},
                                "nodes": [
                                    {
                                        "number": 42,
                                        "id": "PR_node_42",
                                        "state": "OPEN",
                                        "headRefOid": (
                                            self.implementation_head_sha
                                            if self.phase_b
                                            else self.head_sha
                                        ),
                                        # A PR's historical base can stay frozen
                                        # while phase A advances the target.
                                        "baseRefOid": self.base_sha,
                                        "baseRefName": "main",
                                    }
                                ],
                            },
                        }
                    }
                },
            )
        if url.endswith("/git/ref/heads/main"):
            return self._response(
                url,
                {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.target_sha}},
            )
        if "/git/ref/heads/agentic-integration%2F" in url:
            if self.staging_sha is None:
                return self._response(url, {"message": "Not Found"}, status=404)
            return self._response(url, {"object": {"sha": self.staging_sha}})
        if "/contents/.agents/tasks/0012.json?ref=" in url:
            if url.endswith(f"?ref={self.base_sha}"):
                return self._response(url, {"message": "Not Found"}, status=404)
            task = self._task(
                claimed=(
                    self.phase_b
                    and url.endswith(f"?ref={self.implementation_head_sha}")
                )
            )
            return self._response(
                url,
                {
                    "type": "file",
                    "path": self.task_path,
                    "encoding": "base64",
                    "content": base64.b64encode(
                        json.dumps(task, sort_keys=True).encode()
                    ).decode(),
                },
            )
        if "/compare/" in url:
            if self.phase_b:
                base_sha = self.merge_sha
                head_sha = self.implementation_head_sha
                files = [
                    {"filename": self.task_path, "status": "modified"},
                    {"filename": "src/controller.py", "status": "modified"},
                ]
            else:
                base_sha = self.base_sha
                head_sha = self.head_sha
                files = [{"filename": self.task_path, "status": "added"}]
            return self._response(
                url,
                {
                    "status": "ahead",
                    "ahead_by": 1,
                    "behind_by": 0,
                    "total_commits": 1,
                    "base_commit": {"sha": base_sha},
                    "merge_base_commit": {"sha": base_sha},
                    "commits": [{"sha": head_sha}],
                    "files": files,
                },
            )
        if "/check-runs?" in url:
            subject = url.split("/commits/", 1)[1].split("/", 1)[0]
            assert subject in {
                self.head_sha,
                self.merge_sha,
                self.implementation_head_sha,
            }
            runs = [
                {
                    "name": name,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"id": app_id},
                }
                for name, app_id in pilot.REQUIRED_GITHUB_CHECK_APPS.items()
            ]
            return self._response(
                url, {"total_count": len(runs), "check_runs": runs}
            )
        if method == "POST" and url.endswith("/git/refs"):
            assert isinstance(payload, dict)
            assert payload["sha"] == self.base_sha
            self.staging_sha = self.base_sha
            return self._response(url, {"object": {"sha": self.base_sha}}, status=201)
        if method == "POST" and url.endswith("/merges"):
            assert self.staging_sha == self.base_sha
            self.staging_sha = self.merge_sha
            return self._response(
                url,
                {
                    "sha": self.merge_sha,
                    "commit": {"tree": {"sha": self.tree_sha}},
                    "parents": [{"sha": self.base_sha}, {"sha": self.head_sha}],
                },
                status=201,
            )
        if url.endswith(f"/git/commits/{self.merge_sha}"):
            return self._response(
                url,
                {
                    "sha": self.merge_sha,
                    "tree": {"sha": self.tree_sha},
                    "parents": [{"sha": self.base_sha}, {"sha": self.head_sha}],
                },
            )
        if method == "POST" and f"/statuses/{self.merge_sha}" in url:
            assert isinstance(payload, dict)
            return self._response(url, payload, status=201)
        raise AssertionError((method, url, payload))


class _GitHubIntegration:
    def __init__(self) -> None:
        self.constructed: list[Any] = []
        self.verified: list[Any] = []
        self.published: list[tuple[Any, dict[str, str]]] = []
        self.merged: list[Any] = []
        self.submission_paths = ("src/controller.py",)
        self.submission_escalations: tuple[str, ...] = ()
        self.coordination_metadata_paths: tuple[str, ...] = ()
        self.target_sha = "d" * 40
        self.raise_target_moved_in: str | None = None
        self.observed_moved_target = "8" * 40

    def construct_candidate(self, spec: Any) -> Any:
        self.constructed.append(spec)
        if self.raise_target_moved_in == "construct":
            raise GitHubTargetMoved(self.observed_moved_target)
        return SimpleNamespace(
            candidate_id=spec.candidate_id,
            repository=spec.repository,
            target_branch=spec.target_branch,
            target_sha=spec.target_sha,
            head_sha=spec.head_sha,
            prospective_merge_sha="e" * 40,
            prospective_tree_sha="f" * 40,
            staging_ref=f"refs/heads/agentic-integration/{spec.candidate_id}",
            required_checks=spec.required_checks,
        )

    def verify_submission(self, spec: Any) -> Any:
        return SimpleNamespace(
            base_sha=spec.base_sha,
            head_sha=spec.head_sha,
            target_sha=spec.target_sha,
            paths=self.submission_paths,
            checks=spec.required_checks,
            evidence=("github-compare:trusted",),
            goal_contract={
                "schema_version": "1",
                "objective": "Ship the exact reviewed change.",
                "scope": ["src/controller.py"],
                "acceptance_criteria": ["Required checks pass."],
                "non_goals": ["No unrelated changes."],
                "constraints": ["No destructive operation."],
            },
            escalation_reasons=self.submission_escalations,
            coordination_metadata_paths=self.coordination_metadata_paths,
            pull_request_number=42,
            pull_request_node_id="PR_node_42",
            reviewer_system_policy_version=REVIEWER_SYSTEM_POLICY_VERSION,
            reviewer_system_policy_sha256=REVIEWER_SYSTEM_POLICY_SHA256,
            claim_authority=spec.claim_authority,
            submission_kind=spec.submission_kind,
        )

    def resolve_pull_request_subject(self, **subject: str) -> dict[str, object]:
        if self.raise_target_moved_in == "resolve":
            raise GitHubTargetMoved(self.observed_moved_target)
        return {
            "number": 42,
            "node_id": "PR_node_42",
            "head_sha": subject["head_sha"],
            "base_sha": subject["base_sha"],
            "target_branch": subject["target_branch"],
            "state": "OPEN",
        }

    def resolve_merged_pull_request_subject(self, **subject: object) -> dict[str, object]:
        return {
            "number": subject["pull_request_number"],
            "node_id": subject["pull_request_node_id"],
            "head_sha": subject["head_sha"],
            "target_branch": subject["target_branch"],
            "merge_commit_sha": subject["merge_commit_sha"],
            "state": "MERGED",
        }

    def observe_target(self, **_subject: str) -> str:
        return self.target_sha

    def verify_task_coordination_metadata(self, **subject: str) -> dict[str, object]:
        return {
            "path": f".agents/tasks/{subject['task_id']}.json",
            "goal_sha256": "9" * 64,
            "escalation_reasons": [],
        }

    def verify_task_proposal_metadata(self, **subject: str) -> dict[str, object]:
        return self.verify_task_coordination_metadata(**subject)

    def verify_candidate(self, candidate: Any) -> dict[str, str]:
        self.verified.append(candidate)
        if self.raise_target_moved_in == "verify":
            raise GitHubTargetMoved(self.observed_moved_target)
        return {check: "success" for check in candidate.required_checks}

    def publish_isolated_verification(self, candidate: Any, **evidence: str) -> bool:
        self.published.append((candidate, evidence))
        return True

    def verify_post_merge_signal(self, spec: Any) -> Any:
        return SimpleNamespace(
            merge_id=spec.merge_id,
            repository=spec.repository,
            target_branch=spec.target_branch,
            previous_target_sha=spec.previous_target_sha,
            merge_commit_sha=spec.merge_commit_sha,
            observed_target_sha=spec.merge_commit_sha,
            signal=spec.claimed_signal,
            checks=spec.required_checks,
            evidence=(f"github-post-merge-target:{spec.merge_commit_sha}",),
        )

    def merge(
        self,
        authorization: Any,
        *,
        pull_request_number: int,
        pull_request_node_id: str,
    ) -> str:
        assert pull_request_number == 42
        assert pull_request_node_id == "PR_node_42"
        self.merged.append(authorization)
        if self.raise_target_moved_in == "merge":
            raise GitHubTargetMoved(self.observed_moved_target)
        self.target_sha = authorization.prospective_merge_sha
        return authorization.prospective_merge_sha


def _pilot_merge_gateway() -> tuple[pilot.PilotGitHubMergeGateway, _GitHubIntegration]:
    integration = _GitHubIntegration()
    gateway = pilot.PilotGitHubMergeGateway(
        integration,
        project_id=pilot.EXPECTED_PROJECT_ID,
        git_host_repository_id=pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
        repository="TobiasEdman/example-consumer",
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        required_checks=pilot.REQUIRED_GITHUB_CHECKS,
        policy_version="2026-08-21.1",
        policy_commit="a" * 40,
        policy_hash="b" * 64,
        integration_app_id=4242,
        isolated_verification_check=pilot.ISOLATED_VERIFICATION_CHECK,
    )
    return gateway, integration


def test_github_merge_gateway_binds_candidate_and_exact_checks() -> None:
    gateway, integration = _pilot_merge_gateway()
    request = MergeCandidateRequest(
        candidate_id="assignment-1",
        repository_id=pilot.EXPECTED_PROJECT_ID,
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        head_sha="c" * 40,
        target_sha="d" * 40,
        policy_version="2026-08-21.1",
        policy_commit="a" * 40,
        policy_hash="b" * 64,
    )
    constructed = gateway.construct_candidate(request)
    verified = gateway.verify_candidate(constructed)

    assert verified.checks == pilot.REQUIRED_GITHUB_CHECKS
    assert verified.evidence[0] == (
        "github-staging-ref:refs/heads/agentic-integration/assignment-1"
    )
    assert integration.constructed[0].candidate_id == request.candidate_id
    assert integration.constructed[0].repository == "TobiasEdman/example-consumer"
    assert pilot.GOVERNANCE_CHECK not in integration.constructed[0].required_checks

    outside_scope = MergeCandidateRequest(
        **{**request.__dict__, "repository_id": "unrelated-project"}
    )
    with pytest.raises(pilot.ConfigurationError, match="outside the pilot scope"):
        gateway.verify_candidate(outside_scope)


def test_github_gateway_derives_submission_paths_and_checks() -> None:
    gateway, integration = _pilot_merge_gateway()
    request = SubmissionVerificationRequest(
        organization_id=pilot.EXPECTED_ORGANIZATION_ID,
        repository_id=pilot.EXPECTED_PROJECT_ID,
        task_id="0012",
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        head_sha="c" * 40,
        base_sha="d" * 40,
        target_sha="d" * 40,
        policy_version="2026-08-21.1",
        policy_commit="a" * 40,
        policy_hash="b" * 64,
        claim_authority=_service_claim_authority(task_id="0012"),
    )
    verified = gateway.verify_submission(request)
    assert verified.changed_paths == ("src/controller.py",)
    assert verified.deterministic_checks_passed is True
    assert verified.verification_evidence["metadata"]["source"] == "github-app"
    assert verified.escalation_reasons == ()

    integration.submission_paths = (".agents/schema.json",)
    integration.submission_escalations = ("public_publication",)
    escalated = gateway.verify_submission(request)
    assert escalated.escalation_reasons == (
        "public_publication",
        "security_or_legal",
    )

    integration.submission_paths = (".agents/tasks/0012.json", "src/controller.py")
    integration.coordination_metadata_paths = (".agents/tasks/0012.json",)
    integration.submission_escalations = ()
    task_metadata = gateway.verify_submission(request)
    assert task_metadata.escalation_reasons == ()

    integration.submission_paths = (
        ".agents/tasks/0012.json",
        ".agents/handoffs/handoff-0012.json",
        "src/controller.py",
    )
    handoff_change = gateway.verify_submission(request)
    assert handoff_change.escalation_reasons == ("security_or_legal",)

    with pytest.raises(pilot.ConfigurationError, match="another organization"):
        gateway.verify_submission(
            SubmissionVerificationRequest(**{**request.__dict__, "organization_id": "other-org"})
        )


def test_github_gateway_preserves_task_proposal_subject_through_merge() -> None:
    gateway, integration = _pilot_merge_gateway()
    task_path = ".agents/tasks/0012.json"
    integration.submission_paths = (task_path,)
    integration.coordination_metadata_paths = (task_path,)
    verification = gateway.verify_submission(
        SubmissionVerificationRequest(
            organization_id=pilot.EXPECTED_ORGANIZATION_ID,
            repository_id=pilot.EXPECTED_PROJECT_ID,
            task_id="0012",
            target_branch=pilot.EXPECTED_TARGET_BRANCH,
            head_sha="c" * 40,
            base_sha="d" * 40,
            target_sha="d" * 40,
            policy_version="2026-08-21.1",
            policy_commit="a" * 40,
            policy_hash="b" * 64,
            claim_authority=_service_claim_authority(task_id="0012"),
            submission_kind="task_proposal",
        )
    )

    assert verification.submission_kind == "task_proposal"
    assert verification.changed_paths == (task_path,)
    request = replace(
        _merge_execution_request(),
        submission_kind="task_proposal",
        coordination_metadata_paths=(task_path,),
    )
    result = gateway.merge(request)
    assert result.submission_kind == "task_proposal"
    assert integration.merged[-1].candidate_id == request.candidate_id


def test_real_app_transport_establishes_phase_a_then_verifies_phase_b() -> None:
    sender = _PhaseAGitHubAppSender()
    clock = datetime(2026, 8, 21, 12, tzinfo=timezone.utc).timestamp
    transport = GitHubAppTransport(
        owner="TobiasEdman",
        repository="example-consumer",
        repository_id=int(pilot.EXPECTED_GIT_HOST_REPOSITORY_ID),
        protected_branch=pilot.EXPECTED_TARGET_BRANCH,
        app_id=4242,
        installation_id=23,
        private_key_pem="phase-a-private-key",
        isolated_verification_check=pilot.ISOLATED_VERIFICATION_CHECK,
        sender=sender,
        jwt_encoder=lambda payload, key, algorithm: "phase-a-app-jwt",
        clock=clock,
    )
    integration = GitHubIntegration(
        transport,
        required_check_apps=pilot.REQUIRED_GITHUB_CHECK_APPS,
        integration_app_id=4242,
        governance_check=pilot.GOVERNANCE_CHECK,
        isolated_verification_check=pilot.ISOLATED_VERIFICATION_CHECK,
    )
    gateway = pilot.PilotGitHubMergeGateway(
        integration,
        project_id=pilot.EXPECTED_PROJECT_ID,
        git_host_repository_id=pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
        repository="TobiasEdman/example-consumer",
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        required_checks=pilot.REQUIRED_GITHUB_CHECKS,
        policy_version="2026-08-21.1",
        policy_commit="a" * 40,
        policy_hash="b" * 64,
        integration_app_id=4242,
        isolated_verification_check=pilot.ISOLATED_VERIFICATION_CHECK,
    )
    proposal_authority = _service_claim_authority(
        task_id=sender.task_id,
        handoff_commit_sha=sender.head_sha,
    )
    proposal = gateway.verify_submission(
        SubmissionVerificationRequest(
            organization_id=pilot.EXPECTED_ORGANIZATION_ID,
            repository_id=pilot.EXPECTED_PROJECT_ID,
            task_id=sender.task_id,
            target_branch=pilot.EXPECTED_TARGET_BRANCH,
            head_sha=sender.head_sha,
            base_sha=sender.base_sha,
            target_sha=sender.base_sha,
            policy_version="2026-08-21.1",
            policy_commit="a" * 40,
            policy_hash="b" * 64,
            claim_authority=proposal_authority,
            submission_kind="task_proposal",
        )
    )
    assert proposal.changed_paths == (sender.task_path,)
    assert proposal.submission_kind == "task_proposal"

    candidate = gateway.construct_candidate(
        MergeCandidateRequest(
            candidate_id="phase-a-0012",
            repository_id=pilot.EXPECTED_PROJECT_ID,
            target_branch=pilot.EXPECTED_TARGET_BRANCH,
            head_sha=sender.head_sha,
            target_sha=sender.base_sha,
            policy_version="2026-08-21.1",
            policy_commit="a" * 40,
            policy_hash="b" * 64,
        )
    )
    gateway.verify_candidate(candidate)
    merge_request = replace(
        _merge_execution_request(),
        candidate_id=candidate.candidate_id,
        prospective_merge_sha=candidate.prospective_merge_sha,
        prospective_tree_sha=candidate.prospective_tree_sha,
        staging_ref=candidate.staging_ref,
        goal_sha256=goal_digest(sender.goal),
        coordination_metadata_paths=(sender.task_path,),
        claim_authority=proposal_authority,
        claim_authority_sha256=claim_authority_digest(proposal_authority),
        submission_kind="task_proposal",
    )
    merged = gateway.merge(merge_request)
    assert merged.merge_commit_sha == sender.merge_sha
    assert sender.target_sha == sender.merge_sha

    sender.begin_phase_b()
    implementation_authority = _service_claim_authority(
        task_id=sender.task_id,
        handoff_commit_sha=sender.implementation_head_sha,
    )
    implementation = gateway.verify_submission(
        SubmissionVerificationRequest(
            organization_id=pilot.EXPECTED_ORGANIZATION_ID,
            repository_id=pilot.EXPECTED_PROJECT_ID,
            task_id=sender.task_id,
            target_branch=pilot.EXPECTED_TARGET_BRANCH,
            head_sha=sender.implementation_head_sha,
            base_sha=sender.merge_sha,
            target_sha=sender.merge_sha,
            policy_version="2026-08-21.1",
            policy_commit="a" * 40,
            policy_hash="b" * 64,
            claim_authority=implementation_authority,
            submission_kind="implementation",
        )
    )
    assert implementation.submission_kind == "implementation"
    assert implementation.goal_contract == sender.goal
    assert implementation.changed_paths == (
        sender.task_path,
        "src/controller.py",
    )
    assert implementation.coordination_metadata_paths == (sender.task_path,)


@pytest.mark.parametrize(
    "path",
    [
        ".github/scripts/classify-pr.sh",
        ".github/workflows/ci.yml",
        "deploy/systemd/multi-agentic-pilot-worker@.service",
        "pyproject.toml",
        "uv.lock",
        "scripts/provision_pilot_identity.py",
        "scripts/run_pilot_service.py",
        "scripts/run_pilot_worker.py",
        "scripts/sign_pilot_operator_authorization.py",
        "src/agentic_task/approval.py",
        "src/agentic_task/github_app.py",
        "src/agentic_task/goal_contract.py",
        "src/agentic_task/model_provider.py",
        "src/agentic_task/reviewer_policy.py",
        "src/agentic_task/vendor_identity.py",
        "src/agentic_task/verified_toolchain.py",
        "src/agentic_task/worker.py",
        "src/agentic_task/resources/toolchain-lock.json",
    ],
)
def test_production_gateway_terminally_classifies_control_plane_paths(
    path: str,
) -> None:
    gateway, integration = _pilot_merge_gateway()
    integration.submission_paths = (path,)
    integration.submission_escalations = ()
    request = SubmissionVerificationRequest(
        organization_id=pilot.EXPECTED_ORGANIZATION_ID,
        repository_id=pilot.EXPECTED_PROJECT_ID,
        task_id="0012",
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        head_sha="c" * 40,
        base_sha="d" * 40,
        target_sha="d" * 40,
        policy_version="2026-08-21.1",
        policy_commit="a" * 40,
        policy_hash="b" * 64,
        claim_authority=_service_claim_authority(task_id="0012"),
    )

    verified = gateway.verify_submission(request)

    assert verified.escalation_reasons == ("security_or_legal",)


def _merge_execution_request() -> MergeExecutionRequest:
    required_apps = tuple(
        sorted(
            (name, f"github-app:{pilot.REQUIRED_GITHUB_CHECK_APPS[name]}")
            for name in pilot.REQUIRED_GITHUB_CHECKS
        )
    )
    required_digest = hashlib.sha256(
        json.dumps(
            [list(item) for item in required_apps], sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    claim_authority = _service_claim_authority(
        task_id="0012", handoff_commit_sha="c" * 40
    )
    return MergeExecutionRequest(
        candidate_id="candidate-1",
        repository_id=pilot.EXPECTED_PROJECT_ID,
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        head_sha="c" * 40,
        target_sha="d" * 40,
        prospective_merge_sha="e" * 40,
        prospective_tree_sha="f" * 40,
        staging_ref="refs/heads/agentic-integration/candidate-1",
        authorization_id="authorization-1",
        goal_sha256="9" * 64,
        policy_version="2026-08-21.1",
        policy_commit="a" * 40,
        policy_hash="b" * 64,
        required_ci_sha256=required_digest,
        required_check_apps=required_apps,
        successful_check_results=tuple(
            (name, app_id, "e" * 40, "success") for name, app_id in required_apps
        ),
        pull_request_number=42,
        pull_request_node_id="PR_node_42",
        reviewer_system_policy_version=REVIEWER_SYSTEM_POLICY_VERSION,
        reviewer_system_policy_sha256=REVIEWER_SYSTEM_POLICY_SHA256,
        task_id="0012",
        coordination_metadata_paths=(),
        claim_authority=claim_authority,
        claim_authority_sha256=claim_authority_digest(claim_authority),
    )


def test_github_merge_gateway_executes_without_forwarding_service_token() -> None:
    gateway, integration = _pilot_merge_gateway()
    request = _merge_execution_request()
    result = gateway.merge(request)

    assert result.observed_head_sha == request.head_sha
    assert result.observed_target_sha == request.target_sha
    assert result.merge_commit_sha == request.prospective_merge_sha
    assert integration.merged[0].candidate_id == request.candidate_id
    assert not hasattr(integration.merged[0], "authorization_token")


@pytest.mark.parametrize("phase", ["construct", "verify", "resolve", "merge"])
def test_pilot_gateway_translates_typed_target_move_from_each_phase(phase: str) -> None:
    gateway, integration = _pilot_merge_gateway()
    integration.raise_target_moved_in = phase

    with pytest.raises(TargetMovedError) as raised:
        if phase == "construct":
            gateway.construct_candidate(
                MergeCandidateRequest(
                    candidate_id="assignment-target-move",
                    repository_id=pilot.EXPECTED_PROJECT_ID,
                    target_branch=pilot.EXPECTED_TARGET_BRANCH,
                    head_sha="c" * 40,
                    target_sha="d" * 40,
                    policy_version="2026-08-21.1",
                    policy_commit="a" * 40,
                    policy_hash="b" * 64,
                )
            )
        elif phase == "verify":
            candidate = gateway.construct_candidate(
                MergeCandidateRequest(
                    candidate_id="assignment-target-move",
                    repository_id=pilot.EXPECTED_PROJECT_ID,
                    target_branch=pilot.EXPECTED_TARGET_BRANCH,
                    head_sha="c" * 40,
                    target_sha="d" * 40,
                    policy_version="2026-08-21.1",
                    policy_commit="a" * 40,
                    policy_hash="b" * 64,
                )
            )
            integration.raise_target_moved_in = "verify"
            gateway.verify_candidate(candidate)
        else:
            gateway.merge(_merge_execution_request())
    assert raised.value.observed_target_sha == integration.observed_moved_target
    if phase == "resolve":
        assert integration.merged == []


def test_pilot_gateway_reconciles_already_applied_merge_after_lost_response() -> None:
    gateway, integration = _pilot_merge_gateway()
    request = _merge_execution_request()
    integration.target_sha = request.prospective_merge_sha

    result = gateway.merge(request)

    assert result.merge_commit_sha == request.prospective_merge_sha
    assert result.observed_target_sha == request.target_sha
    assert len(integration.merged) == 1


def test_github_gateway_publishes_only_minimized_worker_evidence() -> None:
    gateway, integration = _pilot_merge_gateway()
    candidate = gateway.construct_candidate(
        MergeCandidateRequest(
            candidate_id="assignment-1",
            repository_id=pilot.EXPECTED_PROJECT_ID,
            target_branch=pilot.EXPECTED_TARGET_BRANCH,
            head_sha="c" * 40,
            target_sha="d" * 40,
            policy_version="2026-08-21.1",
            policy_commit="a" * 40,
            policy_hash="b" * 64,
        )
    )
    verification = SimpleNamespace(
        producer_id="pilot-isolated-runner-v1",
        output_sha256="7" * 64,
        signature="8" * 64,
    )
    assert gateway.publish_worker_verification(candidate, verification) is True
    _, evidence = integration.published[0]
    assert evidence == {
        "producer_id": verification.producer_id,
        "output_sha256": verification.output_sha256,
        "signature": verification.signature,
    }


def test_github_gateway_reconciles_monitor_signal_from_live_state() -> None:
    gateway, _ = _pilot_merge_gateway()
    request = MonitorVerificationRequest(
        organization_id=pilot.EXPECTED_ORGANIZATION_ID,
        project_id=pilot.EXPECTED_PROJECT_ID,
        submission_id="submission-1",
        merge_id="merge-1",
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        previous_target_sha="c" * 40,
        head_sha="d" * 40,
        merge_commit_sha="e" * 40,
        policy_version="2026-08-21.1",
        policy_commit="a" * 40,
        policy_hash="b" * 64,
        claimed_signal=MonitorSignal.HEALTHY,
    )

    verified = gateway.verify_monitor_signal(request)

    assert verified.signal is MonitorSignal.HEALTHY
    assert verified.head_sha == request.head_sha
    assert verified.evidence == (f"github-post-merge-target:{request.merge_commit_sha}",)


def test_github_merge_gateway_builder_requires_explicit_app_configuration(
    tmp_path: Path,
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path = tmp_path / "github-app.pem"
    key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    environment = {
        "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE": str(key_path),
        "AGENTIC_GITHUB_APP_ID": "123",
        "AGENTIC_GITHUB_INSTALLATION_ID": "456",
    }
    evidence = {
        "organization_id": pilot.EXPECTED_ORGANIZATION_ID,
        "project_id": pilot.EXPECTED_PROJECT_ID,
        "git_host_repository_id": pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
        "service_identity": pilot.EXPECTED_SERVICE_IDENTITY,
        "target_branch": pilot.EXPECTED_TARGET_BRANCH,
        "policy_version": "2026-08-21.1",
        "policy_commit": "a" * 40,
        "policy_hash": "b" * 64,
        "canonical_remote": "https://github.com/ApprovedPilotOwner/example-consumer.git",
    }

    gateway = pilot.build_github_merge_gateway(environment, evidence)
    assert isinstance(gateway, pilot.PilotGitHubMergeGateway)
    assert gateway._repository == "ApprovedPilotOwner/example-consumer"
    with pytest.raises(pilot.ConfigurationError, match="positive integer"):
        pilot.build_github_merge_gateway({**environment, "AGENTIC_GITHUB_APP_ID": "0"}, evidence)


def test_assignment_issuer_mints_narrow_scoped_credential() -> None:
    identity = AgentIdentity(
        principal_id="reviewer-1",
        delegation_root_id="reviewer-root-1",
        delegation_lineage=(),
        device_id="device-1",
        runtime="codex",
        model="gpt-5.6",
        model_family="openai-gpt-5",
        session_id="session-1",
        credential_id="broad-credential-1",
    )
    catalog = pilot.PilotCatalog(
        raw_hash="catalog",
        clones=(),
        coordination_identities=(),
        human_principals={identity.principal_id: "human-1"},
        principals={identity.principal_id: identity},
        workers=(),
        allowed_model_families=frozenset(),
    )
    now = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)
    assignment = SimpleNamespace(
        assignment_id="assignment-1",
        submission_id="submission-1",
        role=Role.CORRECTNESS,
        expires_at=now + timedelta(minutes=5),
    )
    key = b"service-signing-key-with-at-least-thirty-two-bytes"
    issued = pilot.assignment_credential_issuer(key, catalog)(assignment, identity, now)
    claims = CredentialVerifier(key, clock=lambda: now.timestamp()).verify(
        issued.token,
        organization_id=pilot.EXPECTED_ORGANIZATION_ID,
        project_id=pilot.EXPECTED_PROJECT_ID,
    )
    assert claims.roles == ("correctness",)
    assert claims.submission_id == "submission-1"
    assert claims.assignment_id == "assignment-1"
    assert claims.credential_id == issued.credential_id
    assert issued.expires_at <= assignment.expires_at


class _RevocationCursor:
    def __init__(
        self,
        row: tuple[bool, bool] | None,
        parent_row: tuple[Any, ...] | None,
    ) -> None:
        self.row = row
        self.parent_row = parent_row
        self.parent_query = False
        self.head_query = False

    def execute(self, query: str, params: tuple[str]) -> None:
        assert "FROM credentials" in query or "FROM coordination_heads" in query
        assert params
        self.parent_query = "JOIN agent_principals" in query
        self.head_query = "FROM coordination_heads" in query

    def fetchone(self) -> tuple[Any, ...] | None:
        if self.head_query:
            return None  # This fixture deliberately exercises legacy v2 state.
        return self.parent_row if self.parent_query else self.row


class _RevocationStore:
    def __init__(
        self,
        row: tuple[bool, bool] | None,
        snapshot: dict[str, Any],
        parent_row: tuple[Any, ...] | None = None,
    ) -> None:
        self.row = row
        self.snapshot = snapshot
        self.parent_row = parent_row

    @contextmanager
    def transaction(self) -> Any:
        yield _RevocationCursor(self.row, self.parent_row)

    def latest_snapshot(self, project_id: str) -> dict[str, Any]:
        assert project_id == pilot.EXPECTED_PROJECT_ID
        return self.snapshot


def test_assignment_revocation_uses_atomic_snapshot_metadata() -> None:
    now = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)
    snapshot = {
        "backend": {
            "assignment_credentials": {
                "scoped-1": {
                    "revoked_at": None,
                    "expires_at": "2026-08-21T12:05:00Z",
                    "parent_credential_id": "base-1",
                    "agent_principal_id": "agent-1",
                    "delegation_root_id": "root-1",
                    "session_id": "session-1",
                }
            }
        }
    }
    check = pilot.assignment_aware_revocation_check(
        _RevocationStore(
            None,
            snapshot,
            (
                "agent-1",
                "root-1",
                "session-1",
                False,
                True,
                None,
                None,
                None,
                "base-1",
            ),
        ),
        clock=lambda: now,
    )
    assert check("scoped-1") is False
    assert check("missing") is True

    table_revoked = pilot.assignment_aware_revocation_check(
        _RevocationStore((True, False), snapshot), clock=lambda: now
    )
    assert table_revoked("scoped-1") is True

    parent_revoked = pilot.assignment_aware_revocation_check(
        _RevocationStore(
            None,
            snapshot,
            (
                "agent-1",
                "root-1",
                "session-1",
                True,
                True,
                None,
                None,
                None,
                "base-1",
            ),
        ),
        clock=lambda: now,
    )
    assert parent_revoked("scoped-1") is True


def test_database_dsn_uses_only_secret_file_and_escapes_value(tmp_path: Path) -> None:
    password = tmp_path / "password"
    password.write_text("safe:/?#[]@ password with spaces")
    environment = {
        "AGENTIC_DB_PASSWORD_FILE": str(password),
        "AGENTIC_DB_HOST": "postgres",
        "AGENTIC_DB_USER": "agentic_governance",
        "AGENTIC_DB_NAME": "agentic_governance",
        "AGENTIC_DB_SSLMODE": "disable",
    }
    dsn = pilot.database_dsn(environment)
    assert "safe%3A%2F%3F%23%5B%5D%40%20password%20with%20spaces" in dsn
    assert "safe:/?#[]@ password" not in dsn


def test_runtime_database_grants_are_exactly_read_and_snapshot_append_only() -> None:
    table_grants = [
        (table, "SELECT")
        for table in (
            "repositories",
            "repository_clones",
            "agent_principals",
            "credentials",
            "worker_registrations",
            "human_principals",
            "devices",
            "sessions",
            "audit_events",
            "coordination_snapshots",
            "publication_projects",
            "merge_recovery_projects",
        )
    ] + [("coordination_snapshots", "INSERT")] + [
        (table, privilege)
        for table in (
            "coordination_heads",
            "coordination_records",
            "external_effect_attempts",
            "publication_jobs",
            "merge_effect_attempts",
        )
        for privilege in ("SELECT", "INSERT", "UPDATE")
    ] + [
        (table, privilege)
        for table in (
            "coordination_audit",
            "coordination_replay",
            "external_effect_deliveries",
            "publication_exclusions",
            "merge_effect_subjects",
        )
        for privilege in ("SELECT", "INSERT")
    ]
    flags = (True, True, False, True, True, False, False, False, True)

    class Cursor:
        def __init__(self, *, extra_grant: bool = False) -> None:
            self.extra_grant = extra_grant
            self.query_count = 0

        def execute(self, query: str) -> None:
            self.query_count += 1

        def fetchall(self) -> list[tuple[str, str]]:
            extra = [("audit_events", "UPDATE")] if self.extra_grant else []
            return [*table_grants, *extra]

        def fetchone(self) -> tuple[bool, ...]:
            return flags

    class Store:
        def __init__(self, *, extra_grant: bool = False) -> None:
            self.cursor = Cursor(extra_grant=extra_grant)

        @contextmanager
        def transaction(self) -> Any:
            yield self.cursor

    pilot.require_runtime_database_privileges(Store())
    with pytest.raises(pilot.ConfigurationError, match="not restricted exactly"):
        pilot.require_runtime_database_privileges(Store(extra_grant=True))


class _Backend:
    def __init__(self, counter: int = 0) -> None:
        self.counter = counter

    def capabilities(self) -> dict[str, Any]:
        return {"ok": True, "counter": self.counter}

    def claim(self, request: dict[str, Any]) -> dict[str, Any]:
        self.counter += 1
        return {"ok": True, "counter": self.counter, "request": request}

    def export_state(self) -> dict[str, Any]:
        return {"counter": self.counter}


class _Factory:
    class _Catalog:
        raw_hash = "catalog-hash"

    catalog = _Catalog()
    repository_binding_hash = "repository-binding-hash"

    def create(self) -> _Backend:
        return _Backend()

    def restore(self, state: dict[str, Any]) -> _Backend:
        return _Backend(state["counter"])


class _SnapshotStore:
    def __init__(self) -> None:
        self.snapshot: dict[str, Any] | None = None
        self.mutations = 0

    def latest_snapshot(self, project_id: str) -> dict[str, Any] | None:
        assert project_id == pilot.EXPECTED_PROJECT_ID
        return self.snapshot

    def mutate_snapshot(self, project_id: str, mutation: Any, *, project_result: Any = None) -> Any:
        assert project_id == pilot.EXPECTED_PROJECT_ID
        self.snapshot, result = mutation(self.snapshot)
        class Cursor:
            def execute(self, query: str, params: Any = ()) -> None:
                assert any(table in query for table in ("FROM publication_projects", "FROM publication_jobs", "FROM publication_exclusions"))

            def fetchone(self) -> None:
                return None

            def fetchall(self) -> list[Any]:
                return []

        if project_result is not None:
            project_result(Cursor(), self.snapshot, result)
        self.mutations += 1
        return result


def test_postgres_snapshot_backend_persists_each_authoritative_mutation() -> None:
    store = _SnapshotStore()
    backend = pilot.PostgresSnapshotBackend(store, pilot.EXPECTED_PROJECT_ID, _Factory())
    assert backend.claim({"request_id": "one"})["counter"] == 1
    assert backend.claim({"request_id": "two"})["counter"] == 2
    assert store.mutations == 2
    assert store.snapshot is not None
    assert store.snapshot["state_version"] == "2"
    assert store.snapshot["repository_binding_hash"] == "repository-binding-hash"
    assert store.snapshot["backend"] == {"counter": 2}


class _HealthCursor:
    def execute(self, query: str) -> None:
        assert query == "SELECT 1"

    def fetchone(self) -> tuple[int]:
        return (1,)


class _HealthStore:
    @contextmanager
    def transaction(self) -> Any:
        yield _HealthCursor()


async def _health_request(app: Any) -> tuple[int, bytes]:
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await app(
        {"type": "http", "method": "GET", "path": "/healthz"},
        receive,
        send,
    )
    return messages[0]["status"], messages[1]["body"]


def test_healthcheck_reports_database_readiness_without_authority_data() -> None:
    async def unreachable(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("health request must not reach the authenticated app")

    app = pilot.HealthcheckApp(unreachable, _HealthStore())
    status, body = asyncio.run(_health_request(app))
    assert status == 200
    assert body == b'{"status":"ok"}'
    assert b"pilot" not in body


def test_dockerfile_is_version_pinned_and_runs_non_root() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert (
        dockerfile.count(
            "FROM --platform=linux/arm64 python:3.12.14-slim-bookworm@sha256:"
            "457e0286fc132c4531ea071629ae6959095aa4074f172cd271aedb6950714ae6"
        )
        == 2
    )
    assert (
        "FROM --platform=linux/arm64 ghcr.io/astral-sh/uv:0.11.16@sha256:"
        "c723e4d323af1f70a8489183211d40fd0ba9db2dcb4334ab338bb764d97ae1cf AS uv"
        in dockerfile
    )
    assert "python -m pip install" not in dockerfile
    assert "uv sync --frozen --no-dev --extra service --no-editable" in dockerfile
    assert 'org.opencontainers.image.version="0.7.8"' in dockerfile
    assert 'org.opencontainers.image.revision="${SOURCE_COMMIT}"' in dockerfile
    assert "AGENTIC_SERVICE_SOURCE_COMMIT=${SOURCE_COMMIT}" in dockerfile
    assert "[0-9a-f]{40}" in dockerfile
    assert 'ENTRYPOINT ["/app/.venv/bin/agentic-pilot-service"]' in dockerfile
    assert "scripts/run_pilot_service.py" not in dockerfile
    assert "scripts/provision_pilot_identity.py" not in dockerfile
    assert "USER 10001:10001" in dockerfile
    assert ":latest" not in dockerfile


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI is unavailable")
def test_compose_model_is_valid_hardened_and_local_by_default(tmp_path: Path) -> None:
    assert "AGENTIC_BIND_ADDRESS" not in (ROOT / "compose.yaml").read_text()
    environment = os.environ.copy()
    environment.update(_secret_files(tmp_path))
    service_image = (
        "registry.example.invalid/multi-agentic-governance-pilot:0.7.2@sha256:"
        + "1" * 64
    )
    policy_root = tmp_path / "policy-output"
    policy_root.mkdir()
    shutil.copyfile(
        ROOT / "deploy" / "protected-policy-bundle.inactive.json",
        policy_root / "protected-policy-bundle.json",
    )
    deployment_config = tmp_path / "config"
    deployment_config.mkdir()
    manifest = deployment_config / "provisioning.json"
    catalog = deployment_config / "worker-catalog.json"
    shutil.copyfile(ROOT / "deploy" / "provisioning.example.json", manifest)
    shutil.copyfile(ROOT / "deploy" / "worker-catalog.empty.json", catalog)
    environment.update(
        {
            "AGENTIC_SERVICE_IMAGE": service_image,
            "AGENTIC_WORKER_CATALOG_FILE": str(catalog),
            "AGENTIC_POLICY_BUNDLE_DIR": str(policy_root),
            "AGENTIC_POLICY_BUNDLE_NAME": "protected-policy-bundle.json",
            "AGENTIC_PROVISIONING_MANIFEST_FILE": str(manifest),
        }
    )
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(ROOT / "compose.yaml"),
            "--profile",
            "operator",
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    model = json.loads(result.stdout)
    postgres = model["services"]["postgres"]
    migrate = model["services"]["migrate"]
    operator = model["services"]["operator"]
    governance = model["services"]["governance"]
    assert postgres["image"] == (
        "postgres:17.10-bookworm@sha256:"
        "9b18b78397054fce88a9552e9d5a3ad5bb7fd258c5b3cc1c5028e46373d6ea8f"
    )
    assert migrate["image"] == service_image
    assert operator["image"] == service_image
    assert governance["image"] == service_image
    assert migrate["platform"] == "linux/arm64"
    assert operator["platform"] == "linux/arm64"
    assert governance["platform"] == "linux/arm64"
    assert migrate["user"] == "10001:10001"
    assert operator["user"] == "10001:10001"
    assert governance["user"] == "10001:10001"
    assert operator["entrypoint"] == ["/app/.venv/bin/agentic-pilot-provision"]
    assert governance["healthcheck"]["test"][1] == "/app/.venv/bin/python"
    assert postgres["user"] == "postgres"
    assert "ports" not in postgres
    assert postgres["environment"]["POSTGRES_USER"] == "agentic_migrator"
    assert postgres["environment"]["POSTGRES_PASSWORD_FILE"] == (
        "/run/secrets/postgres_bootstrap_password"
    )
    assert {secret["source"] for secret in postgres["secrets"]} == {
        "postgres_bootstrap_password"
    }
    assert migrate["environment"]["AGENTIC_PROCESS_MODE"] == "migrate"
    assert migrate["environment"]["AGENTIC_DB_USER"] == "agentic_migrator"
    assert migrate["environment"]["AGENTIC_MIGRATION_DIR"] == "/app/migrations"
    assert {secret["source"] for secret in migrate["secrets"]} == {
        "postgres_migration_password",
        "postgres_runtime_password",
    }
    assert operator["profiles"] == ["operator"]
    assert {secret["source"] for secret in operator["secrets"]} == {
        "postgres_migration_password",
        "service_signing_key",
        "policy_evidence_key",
    }
    assert governance["depends_on"]["migrate"]["condition"] == ("service_completed_successfully")
    assert governance["environment"]["AGENTIC_DB_USER"] == "agentic_runtime"
    assert governance["environment"]["AGENTIC_DB_PASSWORD_FILE"] == (
        "/run/secrets/postgres_runtime_password"
    )
    assert governance["ports"][0]["host_ip"] == "127.0.0.1"
    assert governance["read_only"] is True
    assert governance["cap_drop"] == ["ALL"]
    assert governance["healthcheck"]
    assert governance["environment"]["AGENTIC_POLICY_BUNDLE_FILE"] == (
        "/run/policy/protected-policy-bundle.json"
    )
    governance_volumes = {volume["target"]: volume for volume in governance["volumes"]}
    assert governance_volumes["/run/policy"]["source"] == str(policy_root)
    assert governance_volumes["/run/config/provisioning.json"]["source"] == str(manifest)
    assert governance_volumes["/run/config/worker-catalog.json"]["source"] == str(catalog)
    assert {secret["source"] for secret in governance["secrets"]} == {
        "github_app_private_key",
        "postgres_runtime_password",
        "selection_secret",
        "service_signing_key",
        "policy_evidence_key",
        "worker_attestation_key",
    }
    assert all("PASSWORD" not in key or key.endswith("_FILE") for key in governance["environment"])


def test_linux_service_permission_smoke_covers_every_authority_mount() -> None:
    script = (
        ROOT / ".github" / "scripts" / "service-profile-permission-smoke.sh"
    ).read_text(encoding="utf-8")
    assert "--platform linux/arm64" in script
    assert "--user 10001:10001" in script
    assert "for role in migrate operator governance" in script
    for name in (
        "postgres_migration_password",
        "postgres_runtime_password",
        "service_signing_key",
        "selection_secret",
        "policy_evidence_key",
        "worker_attestation_key",
        "github_app_private_key",
        "provisioning.json",
        "worker-catalog.json",
        "protected-policy-bundle.json",
    ):
        assert name in script
    assert "os.O_EXCL" in script
    assert "container output overwrote an existing publication" in script
    assert "10001:10001" in script
    assert "--user 999:999" in script
    assert "postgres_bootstrap_password" in script
    assert "postgres_migration_password" in script
    assert "/usr/bin/sudo /usr/bin/cmp" in script


def _render_launchd_plist(runtime: str, instance: str) -> dict[str, Any]:
    """Render the shipped example the way deploy/launchd/README.md installs it."""

    source = (ROOT / "deploy/launchd/com.multi-agentic.runtime-watcher.plist.example").read_text(
        encoding="utf-8"
    )
    rendered = (
        source.replace("REPLACE-RUNTIME", runtime)
        .replace("REPLACE-INSTANCE", instance)
        .replace("REPLACE-PREFIX", "/usr/local/multi-agentic")
        .replace("REPLACE-ENV-FILE", f"/cfg/watchers/{runtime}/{instance}/watcher.env")
        .replace("REPLACE-WATCHER-BIN", "/usr/local/bin/agentic-pilot-watcher")
        .replace("REPLACE-STATE-DIR", f"/state/watcher-{runtime}-{instance}")
    )
    # plistlib is a strict XML parser; plutil accepts some malformed comments it
    # rejects, so parsing here is the real gate on the shipped example.
    return plistlib.loads(rendered.encode("utf-8"))


def test_launchd_watchers_are_keyed_by_principal_not_only_runtime() -> None:
    """Two principals sharing one runtime must not collide on any install path.

    deploy/README.md requires distinct persistent principals, each holding its own
    0600 governance bearer. Keying the supervisor by runtime alone gave the second
    principal the first's Label, plist name, env file and state directory, which
    silently overwrites the install and shares one credential file.
    """

    first = _render_launchd_plist("claude", "reviewer-01")
    second = _render_launchd_plist("claude", "adjudicator-02")

    assert first["Label"] == "com.multi-agentic.runtime-watcher.claude.reviewer-01"
    assert second["Label"] == "com.multi-agentic.runtime-watcher.claude.adjudicator-02"

    # Every per-install value must differ, not just the label.
    for key in ("Label", "WorkingDirectory", "StandardOutPath", "StandardErrorPath"):
        assert first[key] != second[key], f"{key} collides between principals"
    # The env file is the one that carries the governance bearer path.
    assert first["ProgramArguments"][2] != second["ProgramArguments"][2]

    # The runtime binding stays a separate, visible component of the label.
    assert first["Label"].split(".")[-2] == "claude"
    assert _render_launchd_plist("codex", "reviewer-01")["Label"].endswith(
        ".codex.reviewer-01"
    )


def test_launchd_readme_validates_the_principal_identifier() -> None:
    """The installer must constrain INSTANCE before building any path from it."""

    readme = (ROOT / "deploy/launchd/README.md").read_text(encoding="utf-8")

    assert "^[a-z0-9]+(-[a-z0-9]+)*$" in readme
    assert '[ "${#INSTANCE}" -le 32 ]' in readme

    # Validation must precede every derivation and probe that uses the value.
    # Presence alone is not enough: the first version of this recipe validated
    # after deriving ENV_FILE and STATE and after probing ENV_FILE.
    # Assert each check against each derivation. Taking min() of the two checks
    # would only require the earlier one to come first, so moving INSTANCE
    # validation below the derivations would still pass while reintroducing the
    # defect this test exists to catch.
    checks = {
        "RUNTIME": readme.index("case $RUNTIME in claude|codex"),
        "INSTANCE": readme.index("printf '%s' \"$INSTANCE\""),
    }
    derivations = {
        name: readme.index(name)
        for name in ("ENV_FILE=$HOME/.config", "STATE=$HOME/Library", '[ -r "$ENV_FILE" ]')
    }
    for check_name, check_at in checks.items():
        for derived_name, derived_at in derivations.items():
            assert check_at < derived_at, (
                f"{check_name} is validated after {derived_name!r} is built from it"
            )
    # INSTANCE participates in all four derived install locations.
    assert "watchers/$RUNTIME/$INSTANCE/watcher.env" in readme
    assert "watcher-$RUNTIME-$INSTANCE" in readme
    assert "com.multi-agentic.runtime-watcher.$RUNTIME.$INSTANCE.plist" in readme
    assert 'f"com.multi-agentic.runtime-watcher.{runtime}.{instance}"' in readme
    # launchctl targets the same instance-qualified label.
    assert "runtime-watcher.$RUNTIME.$INSTANCE" in readme
    assert re.search(r"runtime-watcher\.\$RUNTIME(?![.$])", readme) is None


@pytest.mark.parametrize(
    ("instance", "accepted"),
    (
        ("reviewer-01", True),
        ("a", True),
        ("a" * 32, True),
        ("a" * 33, False),          # length is bounded separately from the regex
        ("a--b", False),            # repeated hyphen: prose and check must agree
        ("-lead", False),
        ("trail-", False),
        ("Upper", False),
        ("has_underscore", False),
        ("has.dot", False),         # would split the reverse-DNS label
        ("has space", False),
        ("", False),
    ),
)
def test_launchd_instance_validation_boundaries(instance: str, accepted: bool) -> None:
    """Execute the documented check rather than only asserting it is present."""

    readme = (ROOT / "deploy/launchd/README.md").read_text(encoding="utf-8")
    pattern = re.search(r"grep -Eq '(\^\[a-z0-9\][^']*)'", readme)
    assert pattern is not None, "the INSTANCE regex is no longer in the recipe"

    ok = re.fullmatch(pattern.group(1).strip("^$"), instance) is not None
    ok = ok and len(instance) <= 32
    assert ok is accepted, f"{instance!r}: expected accepted={accepted}"


def test_launchd_readme_does_not_overclaim_credential_isolation() -> None:
    """Per-principal paths stop collisions; they are not process isolation.

    Two LaunchAgents loaded by one macOS account run with that account's full
    ambient authority, so mode 0600 separates accounts, not processes. The
    example must not promise more than the dedicated-account requirement gives.
    """

    plist = (ROOT / "deploy/launchd/com.multi-agentic.runtime-watcher.plist.example").read_text(
        encoding="utf-8"
    )
    assert "NOT process isolation" in plist
    assert "separates accounts, not processes" in plist
    assert "no principal can read another" not in plist


def test_launchd_readme_tracks_current_release_wheel() -> None:
    readme = (ROOT / "deploy/launchd/README.md").read_text(encoding="utf-8")

    assert "multi_agentic-0.7.8-py3-none-any.whl" in readme
    assert "multi_agentic-0.7.0-py3-none-any.whl" not in readme


@pytest.mark.parametrize("field,value", [
    ("project_id", "synthetic-business-app-project"), ("git_host_repository_id", "900000000001"),
    ("canonical_remote", "https://github.com/SyntheticPerson/synthetic-business-app.git"), ("enabled", False),
])
def test_factory_restore_rejects_foreign_in_memory_registration(field, value):
    catalog = pilot.load_worker_catalog(ROOT / "deploy" / "worker-catalog.empty.json",
                                        canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE)
    factory = pilot.GovernanceBackendFactory(catalog, b"s" * 32,
                                            canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE)
    state = factory.create().export_state()
    state["coordination"]["repositories"][pilot.EXPECTED_PROJECT_ID][field] = value
    before = json.dumps(state, sort_keys=True)
    with pytest.raises(pilot.ConfigurationError, match="restored repository"):
        factory.restore(state)
    assert json.dumps(state, sort_keys=True) == before


def test_unchanged_worker_rejects_synthetic_business_app_before_model_or_git(tmp_path):
    path = tmp_path / "synthetic-business-app-bundle.json"
    path.write_text(json.dumps({"canonical_remote": "https://github.com/SyntheticPerson/synthetic-business-app.git",
                                "policy": {}, "policy_commit": "a" * 40}))
    before = path.read_bytes()
    with pytest.raises(pilot_worker.WorkerConfigurationError, match="repository binding"):
        pilot_worker._load_policy(path, b"s" * 32)
    assert path.read_bytes() == before


def test_unchanged_merge_effect_builder_rejects_synthetic_business_app(monkeypatch):
    from agentic_task import pilot_merge_recovery
    from agentic_task.merge_recovery import MergeRecoveryRegistry

    config = SimpleNamespace(enabled=True, project_id="synthetic-business-app-project")
    monkeypatch.setattr(MergeRecoveryRegistry, "config", lambda _self, _cursor: config)

    class Store:
        @contextmanager
        def transaction(self):
            yield object()

    with pytest.raises(pilot.ConfigurationError, match="registered pilot"):
        pilot_merge_recovery.build_dispatcher({"AGENTIC_GITHUB_APP_ID": "4242"}, Store(), object(), object())


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("emergency_stopped", [False, True])
def test_personal_signed_fixture_never_activates_existing_consumers(
    tmp_path, monkeypatch, enabled, emergency_stopped
):
    from test_personal_ruleset_policy import KEY, NOW, synthetic_snapshot, wire
    from test_deployment_profile import registration_template

    snapshot, arguments = synthetic_snapshot()
    context = arguments["context"]
    envelope = policy_verifier.build_personal_fixture_bundle(
        KEY, snapshot_json=wire(snapshot), **arguments,
        now=lambda: datetime.fromtimestamp(NOW, timezone.utc),
    )
    proof = pilot.consume_personal_fixture_bundle(
        envelope, KEY, **arguments, now=lambda: NOW,
    )
    assert proof.policy_commit == arguments["expected_policy_commit"]
    assert not hasattr(proof, "active")
    path = tmp_path / "synthetic-personal-envelope.json"
    path.write_bytes(envelope)
    registration = {
        **registration_template(context),
        "enabled": enabled,
        "emergency_stopped_at": "2026-01-01T00:00:00Z" if emergency_stopped else None,
    }
    loads = []
    original_loader = pilot._load_json_object

    def recording_loader(candidate, label):
        loads.append((candidate, label))
        return original_loader(candidate, label)

    monkeypatch.setattr(pilot, "_load_json_object", recording_loader)
    with pytest.raises(pilot.ConfigurationError, match="unexpected fields"):
        pilot.derive_policy_evidence(
            path, registration, KEY, context=context,
            expected_integration_app_id=arguments["expected_integration_app_id"],
            clock=lambda: NOW,
        )
    assert loads == [(path, "protected policy bundle")]

    class ReadOnlyStore:
        calls = 0

        def registered_repository(self, project_id):
            assert project_id == context.project_id
            self.calls += 1
            return dict(registration)

        def __getattr__(self, name):
            raise AssertionError(f"unexpected service effect: {name}")

    store = ReadOnlyStore()
    resolve = pilot.policy_evidence_resolver(
        store, path, KEY, clock=lambda: NOW, allow_active=True,
        expected_integration_app_id=arguments["expected_integration_app_id"],
        context=context,
    )
    assert store.calls == 1
    with pytest.raises(pilot.ConfigurationError, match="unexpected fields"):
        resolve()
    assert store.calls == 2
    assert loads == [(path, "protected policy bundle")] * 2
    assert path.read_bytes() == envelope


def test_personal_resolver_preserves_only_inactive_v1_sentinel(tmp_path):
    from test_personal_ruleset_policy import KEY, NOW, synthetic_context
    from test_deployment_profile import registration_template

    context = synthetic_context()
    registration = {**registration_template(context), "emergency_stopped_at": None}
    bundle = {name: registration[name] for name in (
        "organization_id", "project_id", "canonical_remote",
        "git_host_repository_id", "target_branch",
    )}
    bundle.update(
        schema_version="1.0", policy=None, policy_commit=None,
        verification=None, signature=None, verified_at=None, expires_at=None,
    )
    path = tmp_path / "synthetic-personal-inactive.json"
    path.write_text(json.dumps(bundle))

    class Store:
        calls = 0

        def registered_repository(self, project_id):
            assert project_id == context.project_id
            self.calls += 1
            return dict(registration)

    store = Store()
    resolve = pilot.policy_evidence_resolver(
        store, path, KEY, context=context, allow_active=True, clock=lambda: NOW,
    )
    inactive = resolve()
    assert inactive["active"] is False
    assert inactive["protected_branch_verified"] is False
    registration["enabled"] = True
    with pytest.raises(pilot.ConfigurationError, match="lacks protected-branch"):
        resolve()
    registration["emergency_stopped_at"] = "2026-01-01T00:00:00Z"
    stopped = resolve()
    assert stopped["active"] is False
    assert stopped["protected_branch_verified"] is False
    assert store.calls == 4
    assert json.loads(path.read_text()) == bundle


@pytest.mark.parametrize("enabled", [False, True])
def test_personal_context_refuses_otherwise_valid_populated_v1(tmp_path, enabled):
    from test_personal_ruleset_policy import KEY, NOW, synthetic_snapshot
    from test_deployment_profile import registration_template

    _, arguments = synthetic_snapshot()
    context = arguments["context"]
    policy = json.loads(arguments["policy_json"])
    registration = {
        **registration_template(context),
        "enabled": enabled,
        "active_policy_commit": arguments["expected_policy_commit"],
        "active_policy_hash": pilot._canonical_hash(policy),
        "policy_version": policy["policy_version"],
        "emergency_stopped_at": None,
    }
    # Invented v1 assertions intentionally satisfy the remaining legacy checks.
    # Only the explicit active-context guard must reject this synthetic bundle.
    payload = {name: registration[name] for name in (
        "organization_id", "project_id", "canonical_remote",
        "git_host_repository_id", "target_branch",
    )}
    payload.update(
        schema_version="1.0", policy=policy,
        policy_commit=arguments["expected_policy_commit"],
        verified_at=NOW, expires_at=NOW + 300,
        verification={
            "source": "authenticated-github-api",
            "repository_full_name": f"{context.github_owner}/{context.github_repository}",
            "repository_private": True,
            "repository_owner_type": "Organization",
            "organization_owned": True,
            "default_branch": context.target_branch,
            "branch_protected": True,
            "branch_protection_hash": "c" * 64,
            "protection": {name: True for name in pilot.REQUIRED_PROTECTION_ASSERTIONS},
            "required_check_apps": dict(context.required_check_apps),
            "integration_app_id": arguments["expected_integration_app_id"],
            "integration_app_slug": context.integration_app_slug,
            "policy_blob_sha": arguments["expected_policy_blob_sha"],
        },
    )
    bundle = {**payload, "signature": policy_verifier.sign_bundle(payload, KEY)}
    assert pilot._valid_policy_evidence_signature(bundle, KEY)
    path = tmp_path / "synthetic-populated-v1.json"
    original = json.dumps(bundle).encode()
    path.write_bytes(original)
    with pytest.raises(pilot.ConfigurationError, match="exact reviewed pilot deployment"):
        pilot.derive_policy_evidence(
            path, registration, KEY, context=context, clock=lambda: NOW,
            expected_integration_app_id=arguments["expected_integration_app_id"],
        )
    assert path.read_bytes() == original
