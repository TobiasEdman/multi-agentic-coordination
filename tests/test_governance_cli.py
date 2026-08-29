from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping

import pytest
from typer.testing import CliRunner

from agentic_task.cli import app
from agentic_task import governance_client
from agentic_task import governance_git
from agentic_task.governance_client import (
    ActivatedRemote,
    GovernanceClientError,
    activate_remote,
    decode_bearer_credential,
    load_json_input,
)
from agentic_task.governance_policy import POLICY_PATH, policy_content_hash


runner = CliRunner()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_governance_git_kills_output_flood_while_running(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: str,
) -> None:
    fake_git = tmp_path / "fake-git"
    redirect = "1>&2" if stream == "stderr" else ""
    fake_git.write_text(
        "#!/bin/sh\n"
        f"while :; do printf '0123456789abcdef' {redirect}; done\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setenv("AGENTIC_GIT_EXECUTABLE", str(fake_git))
    monkeypatch.setattr(governance_git, "MAX_GIT_OUTPUT_BYTES", 4096)

    with pytest.raises(RuntimeError, match="output exceeded"):
        governance_git.run_governance_git(repo, "status", timeout=5)


def test_json_path_input_uses_bounded_nofollow_file(tmp_path: Path) -> None:
    source = tmp_path / "evidence.json"
    source.write_text('{"verdict":"pass"}', encoding="utf-8")

    assert load_json_input(f"@{source}", label="evidence", expected=dict) == {
        "verdict": "pass"
    }

    alias = tmp_path / "alias.json"
    alias.symlink_to(source)
    with pytest.raises(GovernanceClientError, match="owner-controlled regular file"):
        load_json_input(f"@{alias}", label="evidence", expected=dict)

    hardlink = tmp_path / "hardlink.json"
    os.link(source, hardlink)
    with pytest.raises(GovernanceClientError, match="owner-controlled regular file"):
        load_json_input(f"@{hardlink}", label="evidence", expected=dict)


def test_json_path_input_rejects_sparse_file_before_read(tmp_path: Path) -> None:
    source = tmp_path / "evidence.json"
    with source.open("wb") as handle:
        handle.truncate(governance_client.MAX_JSON_INPUT_BYTES + 1)

    with pytest.raises(GovernanceClientError) as raised:
        load_json_input(f"@{source}", label="evidence", expected=dict)

    assert raised.value.code == "json_input_too_large"


def test_json_path_input_detects_parent_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "input"
    parent.mkdir()
    source = parent / "evidence.json"
    source.write_text('{"verdict":"pass"}', encoding="utf-8")
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (replacement / "evidence.json").write_text(
        '{"verdict":"attacker"}', encoding="utf-8"
    )
    parked = tmp_path / "parked"
    real_open = governance_client.open_verified_directory
    swapped = False

    def swapping_open(path: Path, label: str) -> int:
        nonlocal swapped
        descriptor = real_open(path, label)
        if path == parent and not swapped:
            swapped = True
            parent.rename(parked)
            replacement.rename(parent)
        return descriptor

    monkeypatch.setattr(governance_client, "open_verified_directory", swapping_open)

    with pytest.raises(GovernanceClientError, match="parent changed"):
        load_json_input(f"@{source}", label="evidence", expected=dict)


def _policy() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "project_id": "example-consumer-pilot",
        "service_identity": "github-app:example-consumer-governance",
        "policy_version": "2026-08-21.1",
        "repository": {
            "canonical_remote": "https://github.com/TobiasEdman/example-consumer.git",
            "git_host_repository_id": "1000000001",
        },
        "target_branches": ["main"],
        "risk_tiers": {
            "ordinary": {"default": True, "required_checks": ["lint"]},
            "security_governance": {
                "paths": [POLICY_PATH],
                "required_checks": ["lint"],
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
                    "provider": "openai" if model == "codex" else "anthropic",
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
                for model in ("codex", "claude")
            }
        },
        "model_families": {"codex": "openai-gpt-5", "claude": "anthropic-claude"},
        "protected_policy_paths": [POLICY_PATH],
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    _git(repo := tmp_path, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _git(
        repo,
        "remote",
        "add",
        "origin",
        "https://github.com/TobiasEdman/example-consumer.git",
    )
    (repo / "tracked.txt").write_text("base\n")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-qm", "base")
    return repo


def _commit_policy(repo: Path) -> Mapping[str, Any]:
    policy = _policy()
    path = repo / POLICY_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(policy))
    _git(repo, "add", POLICY_PATH)
    _git(repo, "commit", "-qm", "policy")
    return policy


class ExplodingEnvironment(dict[str, str]):
    def __init__(self) -> None:
        super().__init__()
        self.lookups = 0

    def get(self, key: str, default: str = "") -> str:
        self.lookups += 1
        raise AssertionError(f"environment must remain untouched: {key}")


def test_unrelated_repo_performs_no_env_lookup_or_network(repo: Path) -> None:
    environment = ExplodingEnvironment()

    def backend_factory(*_: Any) -> Any:
        raise AssertionError("network backend must not be constructed")

    with pytest.raises(GovernanceClientError) as raised:
        activate_remote(
            repo,
            "main",
            environ=environment,
            backend_factory=backend_factory,
        )

    assert raised.value.code == "governance_no_policy"
    assert environment.lookups == 0


def test_copied_policy_performs_no_env_lookup_or_network(repo: Path) -> None:
    _commit_policy(repo)
    _git(repo, "remote", "set-url", "origin", "https://github.com/another/project.git")
    environment = ExplodingEnvironment()

    with pytest.raises(GovernanceClientError) as raised:
        activate_remote(
            repo,
            "main",
            environ=environment,
            backend_factory=lambda *_: (_ for _ in ()).throw(AssertionError("network")),
        )

    assert raised.value.code == "governance_registration_mismatch"
    assert environment.lookups == 0


def test_active_bootstrap_uses_authenticated_exact_registration(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = _commit_policy(repo)
    commit = _git(repo, "rev-parse", "main")
    now = int(time.time())
    body = json.dumps({"exp": now + 300}).encode()
    import base64

    token_body = base64.urlsafe_b64encode(body).rstrip(b"=").decode()
    token = f"agv1.{token_body}.signature"
    credential_root = repo.parent / "governance-credentials"
    root_values = _bind_credential_root(monkeypatch, credential_root)
    token_file = credential_root / "polling-token"
    token_file.write_text(token + "\n")
    token_file.chmod(0o600)
    environment = {
        "AGENTIC_GOVERNANCE_URL": "https://coordination.example.invalid",
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN": (
            "https://coordination.example.invalid"
        ),
        "AGENTIC_GOVERNANCE_TOKEN_FILE": str(token_file),
        "AGENTIC_VERIFIED_GOVERNANCE_TOKEN_PATH": str(token_file),
        **root_values,
    }
    calls: list[tuple[str, str]] = []
    providers: list[Any] = []

    class Backend:
        def capabilities(self) -> Mapping[str, Any]:
            calls.append(("capabilities", "authenticated"))
            return {
                "registration": {
                    "project_id": policy["project_id"],
                    "service_identity": policy["service_identity"],
                    "canonical_remote": policy["repository"]["canonical_remote"],
                    "git_host_repository_id": "1000000001",
                    "target_branch": "main",
                    "policy_version": policy["policy_version"],
                    "policy_commit": commit,
                    "policy_hash": policy_content_hash(policy),
                    "active": True,
                }
            }

    def factory(endpoint: str, provider: Any) -> Backend:
        credential = provider()
        assert endpoint.startswith("https://")
        assert credential.token == token
        calls.append(("factory", endpoint))
        providers.append(provider)
        return Backend()

    active = activate_remote(repo, "main", environ=environment, backend_factory=factory)

    assert active.target_branch == "main"
    assert active.policy["project_id"] == "example-consumer-pilot"
    assert [item[0] for item in calls] == ["factory", "capabilities"]
    rotated_body = json.dumps({"exp": now + 600}).encode()
    rotated_token = (
        "agv1." + base64.urlsafe_b64encode(rotated_body).rstrip(b"=").decode() + ".rotated"
    )
    replacement = token_file.with_suffix(".new")
    replacement.write_text(rotated_token + "\n")
    replacement.chmod(0o600)
    replacement.replace(token_file)
    assert providers[0]().token == rotated_token


@pytest.mark.parametrize(
    "token",
    ["", "bad", "agv2.e30.signature", "agv1.not-base64.signature"],
)
def test_bearer_decode_rejects_malformed_tokens(token: str) -> None:
    with pytest.raises(GovernanceClientError, match="malformed"):
        decode_bearer_credential(token)


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, operation: str) -> Any:
        def invoke(request: Mapping[str, Any]) -> Mapping[str, Any]:
            self.calls.append((operation, dict(request)))
            result: dict[str, Any] = {"ok": True, "called": operation}
            if operation == "assignment_accept":
                result.update(
                    {
                        "credential": "agv1.scoped.signature",
                        "credential_id": "scoped-credential-1",
                        "expires_at": "2026-08-21T12:05:00Z",
                    }
                )
            return result

        return invoke


def _activate_fake(monkeypatch: pytest.MonkeyPatch, backend: FakeBackend) -> None:
    import agentic_task.governance_cli as module

    monkeypatch.setattr(
        module,
        "activate_remote",
        lambda repo, target: ActivatedRemote(backend, _policy(), target or "main"),
    )


def _bind_credential_root(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> dict[str, str]:
    root.mkdir(mode=0o700)
    marker = root.stat()
    identity = ":".join(
        str(value)
        for value in (
            marker.st_dev,
            marker.st_ino,
            marker.st_mode & 0o7777,
            marker.st_uid,
        )
    )
    values = {
        "AGENTIC_GOVERNANCE_CREDENTIAL_ROOT": str(root),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT": str(root),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT_IDENTITY": identity,
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


def _json_output(result: Any) -> Mapping[str, Any]:
    assert result.output.count("\n") == 1, result.output
    return json.loads(result.output)


def test_assignment_accept_maps_exact_method_and_idempotency(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    credential_root = repo.parent / "assignment-credentials"
    _bind_credential_root(monkeypatch, credential_root)
    credential_file = credential_root / "assignment-token"

    result = runner.invoke(
        app,
        [
            "assignment",
            "accept",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--credential-file",
            str(credential_file),
            "--session",
            "session-1",
            "--target-branch",
            "main",
            "--request-id",
            "request-1",
        ],
    )

    assert result.exit_code == 0, result.output
    output = _json_output(result)
    assert output["operation"] == "assignment_accept"
    assert "credential" not in output["data"]
    assert output["data"]["credential_file"] == str(credential_file)
    assert credential_file.read_text() == "agv1.scoped.signature\n"
    assert credential_file.stat().st_mode & 0o777 == 0o600
    assert backend.calls == [
        (
            "assignment_accept",
            {
                "submission_id": "submission-1",
                "assignment_id": "assignment-1",
                "session_id": "session-1",
                "request_id": "request-1",
                "idempotency_key": "request-1",
            },
        )
    ]


def test_assignment_accept_refuses_existing_secret_path_before_remote_call(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    credential_root = repo.parent / "existing-credentials"
    _bind_credential_root(monkeypatch, credential_root)
    credential_file = credential_root / "existing-token"
    credential_file.write_text("must-not-change\n")
    credential_file.chmod(0o600)

    result = runner.invoke(
        app,
        [
            "assignment",
            "accept",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--credential-file",
            str(credential_file),
            "--session",
            "session-1",
            "--target-branch",
            "main",
        ],
    )

    assert result.exit_code == 1
    assert _json_output(result)["error"]["code"] == "secret_file_exists"
    assert credential_file.read_text() == "must-not-change\n"
    assert backend.calls == []


def test_assignment_accept_refuses_output_outside_bound_credential_root(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    credential_root = repo.parent / "bound-credentials"
    _bind_credential_root(monkeypatch, credential_root)
    outside = repo.parent / "outside-token"

    result = runner.invoke(
        app,
        [
            "assignment",
            "accept",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--credential-file",
            str(outside),
            "--session",
            "session-1",
            "--target-branch",
            "main",
        ],
    )

    assert result.exit_code == 1
    assert _json_output(result)["error"]["code"] == "invalid_secret_file"
    assert not outside.exists()
    assert backend.calls == []


def test_assignment_accept_root_swap_is_caught_before_remote_mutation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agentic_task.governance_cli as module

    backend = FakeBackend()
    credential_root = repo.parent / "swapped-credentials"
    _bind_credential_root(monkeypatch, credential_root)
    credential_file = credential_root / "assignment-token"
    held_root = repo.parent / "held-credentials"
    activation_calls = 0

    def activate(repo_path: Path, target: str | None) -> ActivatedRemote:
        nonlocal activation_calls
        activation_calls += 1
        if activation_calls == 2:
            credential_root.rename(held_root)
            credential_root.mkdir(mode=0o700)
        return ActivatedRemote(backend, _policy(), target or "main")

    monkeypatch.setattr(module, "activate_remote", activate)
    result = runner.invoke(
        app,
        [
            "assignment",
            "accept",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--credential-file",
            str(credential_file),
            "--session",
            "session-1",
            "--target-branch",
            "main",
        ],
    )

    assert result.exit_code == 1
    assert _json_output(result)["error"]["code"] == "credential_unavailable"
    assert backend.calls == []
    assert not (held_root / "assignment-token").exists()
    assert not credential_file.exists()


def test_assignment_accept_refuses_hardlinked_output_before_remote_mutation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    credential_root = repo.parent / "hardlink-credentials"
    _bind_credential_root(monkeypatch, credential_root)
    source = repo.parent / "source-token"
    source.write_text("do-not-change\n")
    credential_file = credential_root / "assignment-token"
    os.link(source, credential_file)

    result = runner.invoke(
        app,
        [
            "assignment",
            "accept",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--credential-file",
            str(credential_file),
            "--session",
            "session-1",
            "--target-branch",
            "main",
        ],
    )

    assert result.exit_code == 1
    assert _json_output(result)["error"]["code"] == "secret_file_exists"
    assert source.read_text() == "do-not-change\n"
    assert backend.calls == []


def test_submit_derives_sha_paths_and_reads_evidence_file(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_policy(repo)
    _git(repo, "switch", "-qc", "agent/change")
    (repo / "tracked.txt").write_text("changed\n")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-qm", "change")
    evidence = repo / "evidence.json"
    evidence.write_text(
        json.dumps(
            {
                "commands": ["pytest -q"],
                "results": {"passed": True},
            }
        )
    )
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)

    result = runner.invoke(
        app,
        [
            "submit",
            str(repo),
            "--task-id",
            "task-1",
            "--handoff-id",
            "handoff-1",
            "--fencing-token",
            "7",
            "--session",
            "session-1",
            "--evidence",
            f"@{evidence}",
            "--checks-passed",
            "--revision-of-submission-id",
            "submission-previous",
            "--target-branch",
            "main",
            "--request-id",
            "submit-1",
        ],
    )

    assert result.exit_code == 0, result.output
    operation, request = backend.calls[0]
    assert operation == "submit_change"
    assert request["head_sha"] == _git(repo, "rev-parse", "HEAD")
    assert request["target_sha"] == _git(repo, "rev-parse", "main")
    assert request["base_sha"] == request["target_sha"]
    assert request["paths"] == ["tracked.txt"]
    assert request["policy_version"] == "2026-08-21.1"
    assert request["verification_evidence"]["results"]["passed"] is True
    assert request["revision_of_submission_id"] == "submission-previous"
    assert request["submission_kind"] == "implementation"
    assert request["request_id"] == request["idempotency_key"] == "submit-1"


def test_submit_prepare_marks_explicit_task_proposal(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_policy(repo)
    _git(repo, "switch", "-qc", "agent/task-proposal")
    task = repo / ".agents" / "tasks" / "0008.json"
    task.parent.mkdir(parents=True, exist_ok=True)
    task.write_text('{"id":"0008"}\n')
    _git(repo, "add", ".agents/tasks/0008.json")
    _git(repo, "commit", "-qm", "propose task")
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)

    result = runner.invoke(
        app,
        [
            "submit-prepare",
            str(repo),
            "--task-id",
            "0008",
            "--handoff-id",
            "handoff-8",
            "--fencing-token",
            "8",
            "--session",
            "session-1",
            "--evidence",
            '{"results":{"passed":true}}',
            "--checks-passed",
            "--task-proposal",
            "--target-branch",
            "main",
        ],
    )

    assert result.exit_code == 0, result.output
    operation, request = backend.calls[0]
    assert operation == "submit_change"
    assert request["action"] == "prepare"
    assert request["submission_kind"] == "task_proposal"
    assert request["paths"] == [".agents/tasks/0008.json"]


def test_review_accepts_json_literal_and_maps_stable_fields(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    result = runner.invoke(
        app,
        [
            "review",
            "record",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--verdict",
            "approve",
            "--session",
            "session-1",
            "--findings",
            '[{"finding_id":"f1","summary":"safe","blocking":false}]',
            "--checks",
            '["pytest"]',
            "--evidence",
            '["artifact:report"]',
            "--limitations",
            '["none"]',
            "--target-branch",
            "main",
        ],
    )

    assert result.exit_code == 0, result.output
    operation, request = backend.calls[0]
    assert operation == "record_review"
    assert request["findings"][0]["finding_id"] == "f1"
    assert request["review_evidence"] == ["artifact:report"]
    assert request["session_id"] == "session-1"


def test_merge_authorize_sends_trusted_worker_attestation_without_candidate_sha(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    sha = _git(repo, "rev-parse", "HEAD")
    verification = {
        "commit_sha": sha,
        "image_digest": "sha256:" + "1" * 64,
        "command_sha256": "2" * 64,
        "output_sha256": "3" * 64,
        "exit_code": 0,
        "timed_out": False,
    }

    result = runner.invoke(
        app,
        [
            "merge",
            "authorize",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--worker-verification",
            json.dumps(verification),
            "--session",
            "session-1",
            "--target-branch",
            "main",
            "--request-id",
            "authorize-1",
        ],
    )

    assert result.exit_code == 0, result.output
    assert backend.calls == [
        (
            "authorize_merge",
            {
                "submission_id": "submission-1",
                "assignment_id": "assignment-1",
                "head_sha": sha,
                "target_sha": sha,
                "approved": True,
                "worker_verification": verification,
                "session_id": "session-1",
                "request_id": "authorize-1",
                "idempotency_key": "authorize-1",
            },
        )
    ]


def test_merge_authorize_prepares_service_candidate_without_claimed_evidence(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    sha = _git(repo, "rev-parse", "HEAD")

    result = runner.invoke(
        app,
        [
            "merge",
            "authorize",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--session",
            "session-1",
            "--target-branch",
            "main",
            "--request-id",
            "prepare-1",
        ],
    )

    assert result.exit_code == 0, result.output
    assert backend.calls == [
        (
            "authorize_merge",
            {
                "submission_id": "submission-1",
                "assignment_id": "assignment-1",
                "head_sha": sha,
                "target_sha": sha,
                "approved": True,
                "session_id": "session-1",
                "request_id": "prepare-1",
                "idempotency_key": "prepare-1",
            },
        )
    ]


def test_merge_record_does_not_accept_client_observed_merge_evidence(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    result = runner.invoke(
        app,
        [
            "merge",
            "record",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--authorization-id",
            "authorization-1",
            "--session",
            "session-1",
            "--target-branch",
            "main",
            "--request-id",
            "merge-1",
        ],
    )

    assert result.exit_code == 0, result.output
    assert backend.calls == [
        (
            "record_merge",
            {
                "submission_id": "submission-1",
                "assignment_id": "assignment-1",
                "authorization_id": "authorization-1",
                "session_id": "session-1",
                "request_id": "merge-1",
                "idempotency_key": "merge-1",
            },
        )
    ]


def test_structured_json_error_rejects_sensitive_evidence_before_backend(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    result = runner.invoke(
        app,
        [
            "review",
            "record",
            str(repo),
            "--submission-id",
            "submission-1",
            "--assignment-id",
            "assignment-1",
            "--verdict",
            "approve",
            "--session",
            "session-1",
            "--findings",
            '[{"transcript":"do not persist"}]',
            "--target-branch",
            "main",
        ],
    )

    assert result.exit_code == 1
    output = _json_output(result)
    assert output["ok"] is False
    assert output["error"]["code"] == "sensitive_record_field"
    assert "do not persist" not in result.output
    assert backend.calls == []


@pytest.mark.parametrize(
    ("arguments", "operation"),
    [
        (
            ["approval", "status", "--submission-id", "submission-1"],
            "approval_status",
        ),
        (
            [
                "revert",
                "signal",
                "--submission-id",
                "submission-1",
                "--assignment-id",
                "assignment-1",
                "--signal",
                "required_ci_failure",
            ],
            "authorize_revert",
        ),
        (
            [
                "governance",
                "claim",
                "--task-id",
                "task-1",
                "--path",
                "src/**",
                "--lease-seconds",
                "120",
            ],
            "claim",
        ),
    ],
)
def test_command_groups_map_to_canonical_backend_methods(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    operation: str,
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)
    command = [arguments[0], arguments[1], str(repo), *arguments[2:]]
    command.extend(["--session", "session-1", "--target-branch", "main"])
    result = runner.invoke(app, command)
    assert result.exit_code == 0, result.output
    assert backend.calls[0][0] == operation


def test_audit_cursor_maps_to_governance_event_store(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    _activate_fake(monkeypatch, backend)

    result = runner.invoke(
        app,
        [
            "governance",
            "audit",
            str(repo),
            "--session",
            "session-1",
            "--after-audit-id",
            "governance-audit-00000007",
            "--target-branch",
            "main",
        ],
    )

    assert result.exit_code == 0, result.output
    operation, request = backend.calls[0]
    assert operation == "audit_query"
    assert request["after_governance_audit_id"] == "governance-audit-00000007"
    assert "after_audit_id" not in request
