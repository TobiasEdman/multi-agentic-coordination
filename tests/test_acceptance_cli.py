"""Authenticated acceptance commands must cross the verified launcher boundary."""

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentic_task import two_host_acceptance as acceptance
from agentic_task import verified_toolchain as toolchain
from agentic_task.cli import app
from tests.test_installed_review_resources import (
    _activate_verified_environment,
    _repository,
    _verified_environment,
)
from tests.test_two_host_acceptance import _verified_service_environment


OPERATIONS = {
    "capture-session": ["session-config.json", "session.json"],
    "record-provenance": ["provenance-config.json", "provenance.json"],
    "capture-service": ["service-config.json", "audit.json", "status.json"],
    "verify-online": ["bundle.json", "service-config.json"],
}
runner = CliRunner()


@pytest.fixture
def verified_repo(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    _activate_verified_environment(monkeypatch, _verified_environment(repo))
    return repo


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("status", [0, 1, 2])
def test_verified_acceptance_dispatch_preserves_arguments_and_status(
    verified_repo, monkeypatch, operation, status
):
    arguments = [str(verified_repo.parent / name) for name in OPERATIONS[operation]]
    child = ["acceptance", operation, str(verified_repo), *arguments]
    # True selects the existing governance service environment constructor.
    assert toolchain._require_bound_repo("agentic-task", child, verified_repo) is True
    seen = []

    def invoke(values):
        seen.append(values)
        return status

    monkeypatch.setattr(acceptance, "main", invoke)
    result = runner.invoke(app, child)
    assert result.exit_code == status, result.output
    assert seen == [[operation, *arguments]]


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("missing", ["both", "repo", "identity"])
def test_acceptance_requires_context_before_reading_config(
    verified_repo, monkeypatch, operation, missing
):
    if missing in {"both", "repo"}:
        monkeypatch.delenv("AGENTIC_VERIFIED_REPO")
    if missing in {"both", "identity"}:
        monkeypatch.delenv("AGENTIC_VERIFIED_REPO_IDENTITY")
    monkeypatch.setattr(acceptance, "main", lambda _: pytest.fail("read config before context"))
    result = runner.invoke(
        app, ["acceptance", operation, str(verified_repo), *OPERATIONS[operation]]
    )
    assert result.exit_code == 2
    assert "verified repository binding is required" in result.output


@pytest.mark.parametrize("operation", OPERATIONS)
def test_acceptance_rejects_another_repository(verified_repo, monkeypatch, operation):
    other = verified_repo.parent / "another-repo"
    other.mkdir()
    child = ["acceptance", operation, str(other), *OPERATIONS[operation]]
    with pytest.raises(toolchain.VerificationError, match="verified absolute --repo"):
        toolchain._require_bound_repo("agentic-task", child, verified_repo)
    monkeypatch.setattr(acceptance, "main", lambda _: pytest.fail("read another repo's config"))
    result = runner.invoke(app, child)
    assert result.exit_code == 2
    assert "differs from the verified repository" in result.output


@pytest.mark.parametrize("operation", ["capture-host", "assemble", "verify", "unknown"])
def test_offline_and_unknown_commands_do_not_receive_service_context(tmp_path, operation):
    child = ["acceptance", operation, str(tmp_path), "input.json", "output.json"]
    with pytest.raises(toolchain.VerificationError, match="outside verified dispatch"):
        toolchain._require_bound_repo("agentic-task", child, tmp_path)
    assert runner.invoke(app, child).exit_code == 2


def test_acceptance_rechecks_verified_runtime_before_dispatch(verified_repo, monkeypatch):
    monkeypatch.setenv("AGENTIC_VERIFIED_PYTHON_IDENTITY", "changed")
    monkeypatch.setattr(acceptance, "main", lambda _: pytest.fail("accepted stale runtime"))
    result = runner.invoke(
        app, ["acceptance", "capture-session", str(verified_repo), "in.json", "out.json"]
    )
    assert result.exit_code == 2
    assert "verified operator Python changed" in result.output


@pytest.mark.parametrize("mismatch", [None, "origin", "token", "project"])
def test_cli_session_capture_uses_existing_bound_transport(
    verified_repo, tmp_path, monkeypatch, mismatch
):
    token, service = _verified_service_environment(tmp_path)
    environment = dict(os.environ)
    toolchain._configure_governance_service(
        environment,
        service_command=toolchain._require_bound_repo(
            "agentic-task", ["acceptance", "capture-session", str(verified_repo)], verified_repo
        ),
        trust_root=Path(environment["AGENTIC_VERIFIED_RELEASE_ROOT"]),
        runtime_root=Path(environment["AGENTIC_VERIFIED_RUNTIME_ROOT"]),
        operator_prefix=Path(environment["AGENTIC_VERIFIED_OPERATOR_PREFIX"]),
        repo=verified_repo,
        governance_url=service["AGENTIC_GOVERNANCE_URL"],
        credential_root=token.parent,
        origin_file=token.parent / "origin.txt",
        token_file=token,
    )
    _activate_verified_environment(monkeypatch, environment)
    config = {
        "schema": "multi-agentic.two-host-session-capture",
        "schema_version": 1,
        "governance_url": environment["AGENTIC_GOVERNANCE_URL"],
        "governance_token_file": str(token),
        "project_id": "example-consumer-pilot",
        "clone_id": "clone-local",
        "worktree_id": "worktree-local",
        "runtime": "codex",
        "model": "GPT-6",
        "roles": ["integration"],
        "session_id": "session:current",
    }
    if mismatch:
        key, value = {
            "origin": ("governance_url", "https://another.example"),
            "token": ("governance_token_file", str(tmp_path / "other.token")),
            "project": ("project_id", "another-project"),
        }[mismatch]
        config[key] = value
        monkeypatch.setattr(
            acceptance.CredentialFileProvider,
            "get_credential",
            lambda _: pytest.fail("read credential for mismatched config"),
        )
    calls = []

    class Backend:
        def __init__(self, endpoint, provider):
            assert mismatch is None, "opened transport for mismatched config"
            assert endpoint == environment["AGENTIC_GOVERNANCE_URL"]
            assert provider().token == token.read_text().strip()
            calls.append("open")

        def heartbeat(self, request):
            assert request["require_session_binding"] is True
            calls.append("heartbeat")
            return {
                "ok": True,
                "session_binding": {
                    "schema_version": "1",
                    "request_id": request["request_id"],
                    **{
                        key: request[key]
                        for key in (
                            "project_id",
                            "clone_id",
                            "worktree_id",
                            "runtime",
                            "model",
                            "roles",
                            "session_id",
                        )
                    },
                    "credential_id": "credential:current",
                    "agent_principal_id": "agent:tobias",
                    "human_principal_id": "human:tobias",
                    "delegation_root_id": "root:tobias",
                    "device_id": "device:tobias",
                    "started_at": "2026-09-11T10:00:00Z",
                    "status": "active",
                    "expires_at": "2026-09-11T11:00:00Z",
                    "server_time": "2026-09-11T10:05:00Z",
                },
            }

        def close(self):
            calls.append("close")

    original = acceptance.capture_session
    monkeypatch.setattr(
        acceptance, "capture_session", lambda value: original(value, backend_factory=Backend)
    )
    config_path = tmp_path / "session-config.json"
    config_path.write_text(json.dumps(config))
    output = tmp_path / "session.json"
    result = runner.invoke(
        app,
        [
            "acceptance",
            "capture-session",
            str(verified_repo),
            str(config_path),
            str(output),
        ],
    )
    if mismatch:
        assert result.exit_code == 2, result.output
        assert "differs from" in result.output
        assert calls == []
        assert not output.exists()
    else:
        assert result.exit_code == 0, result.output
        assert calls == ["open", "heartbeat", "close"]
        assert (
            json.loads(output.read_text())["session_binding"]["agent_principal_id"]
            == "agent:tobias"
        )
        assert output.stat().st_mode & 0o777 == 0o600
        assert token.read_text().strip() not in result.output + output.read_text()
