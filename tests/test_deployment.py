from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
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
from agentic_task.auth import CredentialIssuer, CredentialVerifier
from agentic_task.coordination import InMemoryCoordinationBackend
from agentic_task.governance_backend import (
    MergeCandidateRequest,
    MergeExecutionRequest,
    MonitorVerificationRequest,
    SubmissionVerificationRequest,
)
from agentic_task.remote import (
    BearerCredential,
    HTTPRequest,
    HTTPResponse,
    RemoteAPIError,
    RemoteCoordinationBackend,
)
from agentic_task.service import CoordinationASGIApp, POLICY_BINDING_FIELDS, POLICY_EVIDENCE_FIELDS


ROOT = Path(__file__).parents[1]
SCRIPT_PATH = ROOT / "scripts" / "run_pilot_service.py"
SPEC = importlib.util.spec_from_file_location("run_pilot_service", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
pilot = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = pilot
SPEC.loader.exec_module(pilot)
VERIFY_PATH = ROOT / "deploy" / "verify_protected_policy.py"
VERIFY_SPEC = importlib.util.spec_from_file_location("verify_protected_policy", VERIFY_PATH)
assert VERIFY_SPEC is not None and VERIFY_SPEC.loader is not None
policy_verifier = importlib.util.module_from_spec(VERIFY_SPEC)
sys.modules[VERIFY_SPEC.name] = policy_verifier
VERIFY_SPEC.loader.exec_module(policy_verifier)
WORKER_PATH = ROOT / "scripts" / "run_pilot_worker.py"
WORKER_SPEC = importlib.util.spec_from_file_location("run_pilot_worker", WORKER_PATH)
assert WORKER_SPEC is not None and WORKER_SPEC.loader is not None
pilot_worker = importlib.util.module_from_spec(WORKER_SPEC)
sys.modules[WORKER_SPEC.name] = pilot_worker
WORKER_SPEC.loader.exec_module(pilot_worker)
HOOK_ADAPTER_PATH = ROOT / "deploy" / "hooks" / "agentic_prewrite_adapter.py"
HOOK_ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "agentic_prewrite_adapter", HOOK_ADAPTER_PATH
)
assert HOOK_ADAPTER_SPEC is not None and HOOK_ADAPTER_SPEC.loader is not None
hook_adapter = importlib.util.module_from_spec(HOOK_ADAPTER_SPEC)
sys.modules[HOOK_ADAPTER_SPEC.name] = hook_adapter
HOOK_ADAPTER_SPEC.loader.exec_module(hook_adapter)
BINDING_PATH = ROOT / "deploy" / "create_active_binding.py"
BINDING_SPEC = importlib.util.spec_from_file_location("create_active_binding", BINDING_PATH)
assert BINDING_SPEC is not None and BINDING_SPEC.loader is not None
active_binding = importlib.util.module_from_spec(BINDING_SPEC)
sys.modules[BINDING_SPEC.name] = active_binding
BINDING_SPEC.loader.exec_module(active_binding)


def _secret_files(tmp_path: Path) -> dict[str, str]:
    values = {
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
    assert hook["command"].startswith(
        "/opt/multi-agentic-governance/sha256-REPLACE_WITH_REVIEWED_WHEEL_SHA256/"
    )
    assert hook["command"].endswith(
        "/bin/agentic-prewrite-adapter"
    )
    assert "example-consumer" not in hook["command"]

    instructions = (ROOT / "deploy" / "hooks" / "README.md").read_text()
    for boundary in (
        "example-consumer worktree",
        "Hook disabling",
        "bypass-hook trust",
        "mutation-capable",
        "permissionDecision: deny",
    ):
        assert boundary in instructions


def test_prewrite_adapter_drops_ambient_python_git_and_secret_environment() -> None:
    environment = hook_adapter._sanitized_environment(
        {
            "AGENTIC_GOVERNANCE_URL": "https://governance.example",
            "AGENTIC_GOVERNANCE_SESSION_ID": "session-1",
            "AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE": "/managed/pilot-binding.json",
            "PYTHONPATH": "/untrusted",
            "GIT_CONFIG_GLOBAL": "/untrusted/gitconfig",
            "MODEL_API_KEY": "must-not-pass",
        }
    )
    assert environment == {
        "HOME": "/nonexistent",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/bin:/bin",
        "AGENTIC_GOVERNANCE_URL": "https://governance.example",
        "AGENTIC_GOVERNANCE_SESSION_ID": "session-1",
        "AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE": "/managed/pilot-binding.json",
    }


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
    assert store.calls == 4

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


def test_policy_verifier_reads_only_owner_private_regular_key(tmp_path: Path) -> None:
    key = tmp_path / "policy-key"
    key.write_bytes(b"policy-evidence-key-with-at-least-thirty-two-bytes")
    key.chmod(0o600)
    assert policy_verifier._read_key(key).startswith(b"policy-evidence")

    key.chmod(0o640)
    with pytest.raises(policy_verifier.VerificationError, match="owner-only"):
        policy_verifier._read_key(key)

    link = tmp_path / "policy-key-link"
    link.symlink_to(key)
    with pytest.raises(policy_verifier.VerificationError, match="owner-only"):
        policy_verifier._read_key(link)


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


class _GitHubIntegration:
    def __init__(self) -> None:
        self.constructed: list[Any] = []
        self.verified: list[Any] = []
        self.published: list[tuple[Any, dict[str, str]]] = []
        self.merged: list[Any] = []

    def construct_candidate(self, spec: Any) -> Any:
        self.constructed.append(spec)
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
            paths=("src/controller.py",),
            checks=spec.required_checks,
            evidence=("github-compare:trusted",),
        )

    def verify_candidate(self, candidate: Any) -> dict[str, str]:
        self.verified.append(candidate)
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

    def merge(self, authorization: Any) -> str:
        self.merged.append(authorization)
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
    gateway, _ = _pilot_merge_gateway()
    request = SubmissionVerificationRequest(
        organization_id=pilot.EXPECTED_ORGANIZATION_ID,
        repository_id=pilot.EXPECTED_PROJECT_ID,
        task_id="task-1",
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        head_sha="c" * 40,
        base_sha="d" * 40,
        target_sha="d" * 40,
        policy_version="2026-08-21.1",
        policy_commit="a" * 40,
        policy_hash="b" * 64,
    )
    verified = gateway.verify_submission(request)
    assert verified.changed_paths == ("src/controller.py",)
    assert verified.deterministic_checks_passed is True
    assert verified.verification_evidence["source"] == "github-app"

    with pytest.raises(pilot.ConfigurationError, match="another organization"):
        gateway.verify_submission(
            SubmissionVerificationRequest(**{**request.__dict__, "organization_id": "other-org"})
        )


def test_github_merge_gateway_executes_without_forwarding_service_token() -> None:
    gateway, integration = _pilot_merge_gateway()
    request = MergeExecutionRequest(
        candidate_id="candidate-1",
        repository_id=pilot.EXPECTED_PROJECT_ID,
        target_branch=pilot.EXPECTED_TARGET_BRANCH,
        head_sha="c" * 40,
        target_sha="d" * 40,
        prospective_merge_sha="e" * 40,
        prospective_tree_sha="f" * 40,
        staging_ref="refs/heads/agentic-integration/candidate-1",
        authorization_id="authorization-1",
        required_checks=pilot.REQUIRED_GITHUB_CHECKS,
    )
    result = gateway.merge(request)

    assert result.observed_head_sha == request.head_sha
    assert result.observed_target_sha == request.target_sha
    assert result.merge_commit_sha == request.prospective_merge_sha
    assert integration.merged[0].candidate_id == request.candidate_id
    assert not hasattr(integration.merged[0], "authorization_token")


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

    def execute(self, query: str, params: tuple[str]) -> None:
        assert "FROM credentials" in query
        assert params
        self.parent_query = "JOIN agent_principals" in query

    def fetchone(self) -> tuple[Any, ...] | None:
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
        )
    ] + [("coordination_snapshots", "INSERT")]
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

    def mutate_snapshot(self, project_id: str, mutation: Any) -> Any:
        assert project_id == pilot.EXPECTED_PROJECT_ID
        self.snapshot, result = mutation(self.snapshot)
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
            "FROM python:3.12.13-slim-bookworm@sha256:"
            "4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2"
        )
        == 2
    )
    assert "uv sync --frozen --no-dev --extra service --no-editable" in dockerfile
    assert "USER 10001:10001" in dockerfile
    assert ":latest" not in dockerfile


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI is unavailable")
def test_compose_model_is_valid_hardened_and_local_by_default(tmp_path: Path) -> None:
    assert "AGENTIC_BIND_ADDRESS" not in (ROOT / "compose.yaml").read_text()
    environment = os.environ.copy()
    environment.update(_secret_files(tmp_path))
    environment.update(
        {
            "AGENTIC_WORKER_CATALOG_FILE": str(ROOT / "deploy" / "worker-catalog.empty.json"),
            "AGENTIC_POLICY_BUNDLE_DIR": str(ROOT / "deploy"),
            "AGENTIC_POLICY_BUNDLE_NAME": "protected-policy-bundle.inactive.json",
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
    assert postgres["user"] == "postgres"
    assert "ports" not in postgres
    assert postgres["environment"]["POSTGRES_USER"] == "agentic_migrator"
    assert postgres["environment"]["POSTGRES_PASSWORD_FILE"] == (
        "/run/secrets/postgres_migration_password"
    )
    assert migrate["environment"]["AGENTIC_PROCESS_MODE"] == "migrate"
    assert migrate["environment"]["AGENTIC_DB_USER"] == "agentic_migrator"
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
        "/run/policy/protected-policy-bundle.inactive.json"
    )
    assert {secret["source"] for secret in governance["secrets"]} == {
        "github_app_private_key",
        "postgres_runtime_password",
        "selection_secret",
        "service_signing_key",
        "policy_evidence_key",
        "worker_attestation_key",
    }
    assert all("PASSWORD" not in key or key.endswith("_FILE") for key in governance["environment"])
