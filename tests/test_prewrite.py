from __future__ import annotations

import io
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Mapping

import pytest

from agentic_task.governance_client import ActivatedRemote, GovernanceClientError
from agentic_task.prewrite import (
    ActiveBinding,
    FENCING_TOKEN_ENV,
    SESSION_ENV,
    TARGET_BRANCH_ENV,
    TASK_ENV,
    PreWriteError,
    evaluate_prewrite,
    main,
)


ROOT = Path(__file__).resolve().parents[1]


class FakeBackend:
    def __init__(self, response: Mapping[str, Any] | None = None) -> None:
        self.response = dict(response or {"ok": True, "authorized": True})
        self.requests: list[dict[str, Any]] = []

    def authorize_write(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.requests.append(dict(request))
        return dict(self.response)


def _payload(tool_name: str, tool_input: Mapping[str, Any], *, cwd: Path = ROOT) -> dict[str, Any]:
    return {
        "cwd": str(cwd),
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_use_id": "tool-123",
        "tool_input": dict(tool_input),
    }


def _environment(**updates: str) -> dict[str, str]:
    result = {
        TARGET_BRANCH_ENV: "main",
        SESSION_ENV: "session-1",
        TASK_ENV: "task-1",
        FENCING_TOKEN_ENV: "7",
        "AGENTIC_GIT_EXECUTABLE": "/usr/bin/git",
    }
    result.update(updates)
    return result


def _active(backend: FakeBackend):
    def activate(repo: Path, branch: str | None) -> ActivatedRemote:
        assert repo == ROOT
        assert branch == "main"
        return ActivatedRemote(backend=backend, policy={}, target_branch="main")

    return activate


def _opted_in(repo: Path, branch: str | None) -> tuple[bool, str | None]:
    assert repo == ROOT
    return True, branch


def _binding(repo: Path = ROOT) -> ActiveBinding:
    return ActiveBinding(
        repository_root=repo,
        organization_id="pilot-org",
        project_id="example-consumer-pilot",
        canonical_remote="https://github.com/example/example-consumer",
        git_host_repository_id="123",
        target_branch="main",
        policy_version="v1",
        policy_commit="a" * 40,
        policy_hash="b" * 64,
        service_identity="governance-pilot",
        adapter_sha256="c" * 64,
        git_executable=Path("/usr/bin/git"),
        git_sha256=hashlib.sha256(Path("/usr/bin/git").read_bytes()).hexdigest(),
        allowed_read_tools=frozenset({"Read", "Glob", "Grep", "view_image", "update_plan"}),
        active_binding_id="active-binding-1",
        active_binding_sha256="d" * 64,
        active_binding_signature_algorithm="hmac-sha256-v1",
        active_binding_signing_key_id="active-binding-hmac-sha256:0123456789abcdef",
        active_binding_signature="hmac-sha256:" + "e" * 64,
        active_binding_registered_at="2026-08-29T00:00:00Z",
        active_binding_expires_at="2099-08-29T00:00:00Z",
        active_binding_status="active",
        bound_agent_principal_id="agent-1",
        bound_human_principal_id="human-1",
        bound_delegation_root_id="delegation-1",
        bound_session_id="session-1",
        bound_credential_id="credential-1",
    )


def _bound_evaluate(
    payload: Mapping[str, Any],
    *,
    environ: Mapping[str, str],
    activator,
    binding: ActiveBinding | None = None,
):
    active_binding = binding or _binding()
    return evaluate_prewrite(
        payload,
        environ=environ,
        activator=activator,
        opt_in_probe=_opted_in,
        binding_loader=lambda repo, environment: active_binding,
        binding_verifier=lambda repo, candidate: None,
    )


def _decision(result: Mapping[str, Any] | None) -> str | None:
    if result is None:
        return None
    return str(result["hookSpecificOutput"]["permissionDecision"])


def test_inactive_repository_is_true_noop_without_service_lookup() -> None:
    calls = 0

    def activate(repo: Path, branch: str | None) -> ActivatedRemote:
        nonlocal calls
        calls += 1
        raise AssertionError("inactive repository must not contact the service")

    result = evaluate_prewrite(
        _payload("apply_patch", {"command": "*** Begin Patch\n*** Update File: x.py\n"}),
        environ={},
        activator=activate,
        opt_in_probe=lambda repo, branch: (False, branch),
    )

    assert result is None
    assert calls == 0


def test_active_capable_repository_without_external_binding_denies() -> None:
    calls = 0

    def activate(repo: Path, branch: str | None) -> ActivatedRemote:
        nonlocal calls
        calls += 1
        raise AssertionError

    result = evaluate_prewrite(
        _payload("Write", {"file_path": "claimed.py"}),
        environ=_environment(),
        activator=activate,
        opt_in_probe=_opted_in,
        binding_loader=lambda repo, environment: None,
    )

    assert _decision(result) == "deny"
    assert "ACTIVE_BINDING_FILE" in str(result)
    assert calls == 0


def test_active_apply_patch_authorizes_all_paths_atomically() -> None:
    backend = FakeBackend()
    patch = "\n".join(
        [
            "*** Begin Patch",
            "*** Update File: src/old.py",
            "*** Move to: src/new.py",
            "*** Delete File: docs/obsolete.md",
            "*** Add File: docs/new.md",
            "*** End Patch",
        ]
    )

    result = _bound_evaluate(
        _payload("apply_patch", {"command": patch}),
        environ=_environment(),
        activator=_active(backend),
    )

    assert result is None
    request_fingerprint = hashlib.sha256(b"session-1\x00tool-123").hexdigest()
    assert backend.requests == [
        {
            "session_id": "session-1",
            "task_id": "task-1",
            "fencing_token": 7,
            "paths": ["docs/new.md", "docs/obsolete.md", "src/new.py", "src/old.py"],
            "request_id": f"prewrite:{request_fingerprint}",
            "idempotency_key": f"prewrite:{request_fingerprint}",
            "active_binding_id": "active-binding-1",
            "active_binding_sha256": "d" * 64,
            "active_binding_signature_algorithm": "hmac-sha256-v1",
            "active_binding_signing_key_id": (
                "active-binding-hmac-sha256:0123456789abcdef"
            ),
            "active_binding_signature": "hmac-sha256:" + "e" * 64,
        }
    ]


@pytest.mark.parametrize(
    "response,code",
    [
        ({"ok": False, "error": {"code": "path_not_claimed"}}, "path_not_claimed"),
        ({"ok": True, "authorized": False}, "did not grant"),
        ({"authorized": True}, "authorization_rejected"),
    ],
)
def test_partial_or_malformed_authorization_denies_whole_edit(
    response: Mapping[str, Any], code: str
) -> None:
    backend = FakeBackend(response)

    result = _bound_evaluate(
        _payload(
            "apply_patch",
            {"command": "*** Update File: claimed.py\n*** Update File: unclaimed.py\n"},
        ),
        environ=_environment(),
        activator=_active(backend),
    )

    assert _decision(result) == "deny"
    assert code in str(result)
    assert backend.requests[0]["paths"] == ["claimed.py", "unclaimed.py"]


def test_active_repository_denies_service_loss_and_missing_claim_context() -> None:
    def unavailable(repo: Path, branch: str | None) -> ActivatedRemote:
        raise GovernanceClientError("remote_configuration_error", "offline")

    payload = _payload("Write", {"file_path": str(ROOT / "src" / "x.py")})
    offline = _bound_evaluate(
        payload,
        environ=_environment(),
        activator=unavailable,
    )
    missing = _bound_evaluate(
        payload,
        environ=_environment(**{SESSION_ENV: ""}),
        activator=_active(FakeBackend()),
    )

    assert _decision(offline) == "deny"
    assert "remote_configuration_error" in str(offline)
    assert _decision(missing) == "deny"
    assert SESSION_ENV in str(missing)


def test_path_escape_and_symlink_escape_deny_before_service_call(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside.txt"
    repo.mkdir()
    outside.write_text("outside", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "escape").symlink_to(outside)
    backend = FakeBackend()

    def active(candidate: Path, branch: str | None) -> ActivatedRemote:
        return ActivatedRemote(backend=backend, policy={}, target_branch="main")

    for raw in ("../outside.txt", "escape", ".git/config"):
        result = _bound_evaluate(
            _payload("Write", {"file_path": raw}, cwd=repo),
            environ=_environment(),
            activator=active,
            binding=_binding(repo),
        )
        assert _decision(result) == "deny"
    assert backend.requests == []


def test_latched_binding_never_downgrades_to_noop_after_local_state_loss() -> None:
    calls = 0

    def activate(repo: Path, branch: str | None) -> ActivatedRemote:
        nonlocal calls
        calls += 1
        raise AssertionError

    def invalid(repo: Path, binding: ActiveBinding) -> None:
        raise PreWriteError("canonical origin changed after activation")

    result = evaluate_prewrite(
        _payload("Write", {"file_path": "claimed.py"}),
        environ=_environment(),
        activator=activate,
        opt_in_probe=lambda repo, branch: (False, branch),
        binding_loader=lambda repo, environment: _binding(),
        binding_verifier=invalid,
    )

    assert _decision(result) == "deny"
    assert "origin changed" in str(result)
    assert calls == 0


def test_latched_binding_denies_when_git_root_disappears() -> None:
    result = evaluate_prewrite(
        _payload("Write", {"file_path": "claimed.py"}, cwd=Path("/does/not/exist")),
        environ=_environment(AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE="/tmp/active-binding.json"),
    )

    assert _decision(result) == "deny"
    assert "repository root" in str(result)


def test_latched_binding_denies_activation_policy_loss() -> None:
    def inactive(repo: Path, branch: str | None) -> ActivatedRemote:
        raise GovernanceClientError("governance_no_policy", "policy missing")

    result = _bound_evaluate(
        _payload("Write", {"file_path": "claimed.py"}),
        environ=_environment(),
        activator=inactive,
    )

    assert _decision(result) == "deny"
    assert "governance_no_policy" in str(result)


def test_unknown_local_or_mcp_tool_is_denied_after_latch() -> None:
    for tool_name in ("mcp__filesystem__write_file", "specialized_mutator", "Agent"):
        result = _bound_evaluate(
            _payload(tool_name, {"path": "claimed.py"}),
            environ=_environment(),
            activator=_active(FakeBackend()),
        )
        assert _decision(result) == "deny"
        assert "not permitted" in str(result)


@pytest.mark.parametrize(
    "command",
    [
        "printf x > claimed.py",
        "tee claimed.py",
        "sed -i s/x/y/ claimed.py",
        'python -c \'open("claimed.py","w").write("x")\'',
        "sh -c 'echo x > claimed.py'",
        "git apply change.patch",
        "git checkout -- claimed.py",
        "git reset --hard",
        "git clean -fd",
        "git status; printf x > claimed.py",
        "rg needle . | tee claimed.py",
        "rg --pre 'sh -c evil' needle .",
    ],
)
def test_shell_default_denies_mutation_and_ambiguity(command: str) -> None:
    result = _bound_evaluate(
        _payload("Bash", {"command": command}),
        environ=_environment(),
        activator=_active(FakeBackend()),
    )
    assert _decision(result) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "pwd",
        "ls -la src",
        "rg -n authorize_write src",
        "git status --short",
        "git diff --no-ext-diff --no-textconv --check",
        "git rev-parse --show-toplevel",
    ],
)
def test_generic_read_only_shell_is_denied_in_governed_sessions(command: str) -> None:
    # Git, file and rg can spawn helper processes or write through their
    # configuration, so no generic command is provably read-only; only the
    # exact pinned governance broker passes.
    result = _bound_evaluate(
        _payload("Bash", {"cmd": command}),
        environ=_environment(),
        activator=_active(FakeBackend()),
    )
    assert _decision(result) == "deny"


def test_direct_console_broker_commands_are_always_denied() -> None:
    base = str(Path(sys.executable).resolve())
    for command in (
        f"{base} governance workspace-status",
        f"{base} governance workspace-claim --task-id t1 --path src/x.py",
        f"{base} governance workspace-publish --subject done --summary ok",
    ):
        result = _bound_evaluate(
            _payload("Bash", {"command": command}),
            environ=_environment(),
            activator=_active(FakeBackend()),
        )
        assert _decision(result) == "deny"


def test_invalid_hook_json_emits_supported_deny_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO("not-json"))
    monkeypatch.setattr("sys.stdout", stdout)

    assert main() == 0
    decoded = json.loads(stdout.getvalue())
    assert decoded["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert decoded["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_context_must_be_parent_environment_not_tool_text() -> None:
    backend = FakeBackend()
    payload = _payload(
        "Write",
        {
            "file_path": "claimed.py",
            "session_id": "model-forged",
            "task_id": "model-forged",
            "fencing_token": 999,
        },
    )

    result = _bound_evaluate(
        payload,
        environ=_environment(),
        activator=_active(backend),
    )

    assert result is None
    assert backend.requests[0]["session_id"] == "session-1"
    assert backend.requests[0]["task_id"] == "task-1"
    assert backend.requests[0]["fencing_token"] == 7
