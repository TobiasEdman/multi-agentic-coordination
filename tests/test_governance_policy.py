from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from jsonschema import ValidationError

from agentic_task.governance_policy import (
    POLICY_PATH,
    POLICY_SCHEMA,
    ActivationState,
    discover_activation,
    normalize_remote,
    policy_content_hash,
    validate_policy,
)


def _policy(**overrides: object) -> dict[str, object]:
    policy: dict[str, object] = {
        "schema_version": "1.0",
        "project_id": "example-consumer-pilot",
        "service_identity": "governance-pilot",
        "policy_version": "1",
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
    policy.update(overrides)
    return policy


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@t.t"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "t"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "remote",
            "add",
            "origin",
            "https://github.com/TobiasEdman/example-consumer.git",
        ],
        check=True,
    )
    (tmp_path / "README.md").write_text("fixture\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "init"], check=True)
    return tmp_path


def _commit_policy(repo: Path, policy: dict[str, object]) -> None:
    path = repo / POLICY_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(policy))
    subprocess.run(["git", "-C", str(repo), "add", POLICY_PATH], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "policy"], check=True)


def test_schema_file_matches_canonical_mapping() -> None:
    on_disk = json.loads(
        (Path(__file__).parents[1] / "schemas/agent-governance.schema.json").read_text()
    )
    assert on_disk == POLICY_SCHEMA


def test_policy_requires_its_own_path_to_be_protected() -> None:
    with pytest.raises(ValidationError):
        validate_policy(_policy(protected_policy_paths=[".github/workflows/**"]))


def test_policy_requires_explicit_model_usage_and_sufficient_budgets() -> None:
    with pytest.raises(ValidationError, match="explicitly inactive"):
        validate_policy(_policy(model_usage=None))

    usage = json.loads(json.dumps(_policy()["model_usage"]))
    profile = usage["profiles"]["codex"]
    profile["per_assignment"] = {
        **profile["per_assignment"],
        "max_total_tokens": profile["per_call"]["max_total_tokens"] - 1,
    }
    with pytest.raises(ValidationError, match="cannot fund"):
        validate_policy(_policy(model_usage=usage))

    usage = json.loads(json.dumps(_policy()["model_usage"]))
    profile = usage["profiles"]["codex"]
    profile["per_call"] = {**profile["per_call"], "max_cost_microusd": 1}
    with pytest.raises(ValidationError, match="cost cannot cover"):
        validate_policy(_policy(model_usage=usage))

    usage = json.loads(json.dumps(_policy()["model_usage"]))
    usage["profiles"]["codex"]["model"] = "another-model"
    with pytest.raises(ValidationError, match="key must equal"):
        validate_policy(_policy(model_usage=usage))

    usage = json.loads(json.dumps(_policy()["model_usage"]))
    del usage["profiles"]["claude"]
    with pytest.raises(ValidationError, match="exactly cover"):
        validate_policy(_policy(model_usage=usage))


def test_policy_cannot_weaken_high_risk_checks_or_model_diversity() -> None:
    policy = _policy()
    policy["risk_tiers"] = {
        "ordinary": {"default": True, "required_checks": ["lint", "build"]},
        "security_governance": {
            "paths": [POLICY_PATH],
            "required_checks": ["lint"],
            "minimum_model_families": 2,
        },
    }
    with pytest.raises(ValidationError, match="may not weaken"):
        validate_policy(policy)

    policy = _policy(model_families={"codex": "same", "claude": "same"})
    with pytest.raises(ValidationError, match="distinct model families"):
        validate_policy(policy)


def test_absent_policy_is_noop_without_registration_lookup(repo: Path) -> None:
    calls = 0

    def lookup(_: str) -> None:
        nonlocal calls
        calls += 1

    result = discover_activation(repo, "main", lookup)
    assert result.state is ActivationState.NO_POLICY
    assert calls == 0


def test_worktree_policy_cannot_activate_feature_branch(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "switch", "-qc", "feature"], check=True)
    _commit_policy(repo, _policy())
    result = discover_activation(repo, "main", lambda _: {})
    assert result.state is ActivationState.NO_POLICY


def test_matching_dual_opt_in_activates(repo: Path) -> None:
    _commit_policy(repo, _policy())
    commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "main"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    registration = {
        "project_id": "example-consumer-pilot",
        "service_identity": "governance-pilot",
        "canonical_remote": "git@github.com:TobiasEdman/example-consumer.git",
        "git_host_repository_id": "1000000001",
        "target_branch": "main",
        "policy_version": "1",
        "policy_commit": commit,
        "policy_hash": policy_content_hash(_policy()),
        "active": True,
    }
    result = discover_activation(repo, "main", lambda _: registration)
    assert result.state is ActivationState.ACTIVE
    assert result.active


def test_registration_identity_mismatch_fails_inactive(repo: Path) -> None:
    _commit_policy(repo, _policy())
    registration = {
        "project_id": "example-consumer-pilot",
        "service_identity": "governance-pilot",
        "canonical_remote": "https://github.com/TobiasEdman/another-repo",
        "target_branch": "main",
    }
    result = discover_activation(repo, "main", lambda _: registration)
    assert result.state is ActivationState.REGISTRATION_MISMATCH
    assert not result.active


def test_copied_policy_in_another_origin_never_contacts_service(repo: Path) -> None:
    _commit_policy(repo, _policy())
    subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin", "https://github.com/other/fork"],
        check=True,
    )
    calls = 0

    def lookup(_: str) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {}

    result = discover_activation(repo, "main", lookup)
    assert result.state is ActivationState.REGISTRATION_MISMATCH
    assert calls == 0


def test_remote_normalization_is_stable() -> None:
    assert normalize_remote("git@github.com:TobiasEdman/example-consumer.git") == normalize_remote(
        "https://github.com/TobiasEdman/example-consumer/"
    )
