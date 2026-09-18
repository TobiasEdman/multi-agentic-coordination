"""Launcher binding and mint step for the App-backed claim authority (spec §5, §9).

The coordination child never sees the App key: the launcher validates the
binding offline, verifies a *second* operator-profile prefix, runs the mint
entrypoint there over a private pipe, hands the child exactly five variables,
and revokes in ``finally``. These tests drive that order with fakes for the
release verification and the bounded subprocess runner; the fresh-prefix
matrix against real installs is release verification, as for 0.7.1.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from agentic_task import claim_authority_mint as mint
from agentic_task import verified_toolchain as toolchain
from agentic_task.github_integration import GitHubError
from tests.test_installed_review_resources import (
    _activate_verified_environment,
    _git,
    _repository,
    _verified_environment,
)

TOKEN = "ghs_" + "a" * 40
NODE = "R_kgDOAbCdEf"
GIT = Path("/usr/bin/git")
NOW = 1789720200.0  # 2026-09-18T08:30:00Z; envelopes expire at 09:00Z


def _envelope(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "token": TOKEN,
        "repository_id": 123,
        "repository_node_id": NODE,
        "app_id": 17,
        "expires_at": "2026-09-18T09:00:00Z",
    }
    value.update(overrides)
    return value


@pytest.fixture
def launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A verified repository plus the paths the binding is checked against."""
    repo = _repository(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", "https://github.com/owner/repo.git")
    environment = _verified_environment(repo)
    _activate_verified_environment(monkeypatch, environment)
    credential_root = tmp_path / "credentials"
    credential_root.mkdir(mode=0o700)
    key_file = credential_root / "app.pem"
    key_file.write_text("-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----\n")
    key_file.chmod(0o600)
    operator_prefix = tmp_path / "operator-prefix"
    operator_prefix.mkdir()
    return {
        "repo": repo,
        "environment": environment,
        "credential_root": credential_root,
        "key_file": key_file,
        "operator_prefix": operator_prefix,
        "coordination_prefix": Path(environment["AGENTIC_VERIFIED_OPERATOR_PREFIX"]),
        "runtime_root": Path(environment["AGENTIC_VERIFIED_RUNTIME_ROOT"]),
        "trust_root": Path(environment["AGENTIC_VERIFIED_RELEASE_ROOT"]),
    }


def _configure(context, arguments, **overrides):
    values = dict(
        tool="agentic-task",
        arguments=arguments,
        service_command=False,
        app_id=17,
        installation_id=23,
        key_file=context["key_file"],
        operator_prefix=context["operator_prefix"],
        repository_id=123,
        trust_root=context["trust_root"],
        runtime_root=context["runtime_root"],
        coordination_prefix=context["coordination_prefix"],
        repo=context["repo"],
        git=GIT,
    )
    values.update(overrides)
    return toolchain._configure_claim_authority(context["environment"], **values)


def _claim_arguments(context) -> list[str]:
    return ["claim", str(context["repo"]), "--remote", "origin"]


# --- offline binding validation -------------------------------------------


def test_absent_binding_is_none_and_partial_binding_is_refused(launcher):
    assert (
        _configure(
            launcher,
            _claim_arguments(launcher),
            app_id=None,
            installation_id=None,
            key_file=None,
            operator_prefix=None,
            repository_id=None,
        )
        is None
    )
    for missing in ("app_id", "installation_id", "key_file", "operator_prefix", "repository_id"):
        with pytest.raises(toolchain.VerificationError, match="together"):
            _configure(launcher, _claim_arguments(launcher), **{missing: None})
    assert "AGENTIC_CLAIM_AUTHORITY_BINDING" not in launcher["environment"]


def test_binding_is_accepted_for_four_commands_only(launcher):
    repo = str(launcher["repo"])
    binding = _configure(launcher, _claim_arguments(launcher))
    assert binding is not None and binding.mint and (binding.owner, binding.repository) == (
        "owner",
        "repo",
    )
    assert _configure(launcher, ["complete", repo, "0001", "--remote=origin"]).mint
    assert _configure(launcher, ["list", repo, "--remote", "origin"]).mint
    assert _configure(launcher, ["doctor", repo]).mint is False
    for refused in (
        {"arguments": ["authority", repo, "--remote", "origin"]},
        {"arguments": ["init", repo, "--apply"]},
        {"arguments": ["uninit", repo]},
        {"arguments": ["governance", "claim", repo], "service_command": True},
        {"arguments": ["submit", repo], "service_command": True},
        {"arguments": _claim_arguments(launcher), "tool": "verify"},
        {"arguments": _claim_arguments(launcher), "tool": "agentic-continuity"},
        {"arguments": []},
    ):
        with pytest.raises(toolchain.VerificationError, match="accepted only for"):
            _configure(launcher, **refused)


@pytest.mark.parametrize("field", ["app_id", "installation_id", "repository_id"])
@pytest.mark.parametrize("value", [0, -1, True])
def test_identifiers_must_be_positive_integers(launcher, field, value):
    with pytest.raises(toolchain.VerificationError, match="positive integer"):
        _configure(launcher, _claim_arguments(launcher), **{field: value})


def test_credential_root_and_key_file_modes_are_enforced(launcher, tmp_path):
    launcher["credential_root"].chmod(0o755)
    with pytest.raises(toolchain.VerificationError, match="credential root must be owner-only"):
        _configure(launcher, _claim_arguments(launcher))
    launcher["credential_root"].chmod(0o700)
    launcher["key_file"].chmod(0o644)
    with pytest.raises(toolchain.VerificationError, match="claim-authority key must be owner-only"):
        _configure(launcher, _claim_arguments(launcher))
    launcher["key_file"].chmod(0o600)
    link = launcher["credential_root"] / "link.pem"
    link.symlink_to(launcher["key_file"])
    with pytest.raises(toolchain.VerificationError, match="owner-only"):
        _configure(launcher, _claim_arguments(launcher), key_file=link)
    empty = launcher["credential_root"] / "empty.pem"
    empty.touch(mode=0o600)
    with pytest.raises(toolchain.VerificationError, match="key file is invalid"):
        _configure(launcher, _claim_arguments(launcher), key_file=empty)
    with pytest.raises(toolchain.VerificationError, match="absolute normalized"):
        _configure(launcher, _claim_arguments(launcher), key_file=Path("relative/app.pem"))


def test_credential_root_must_be_disjoint_from_trusted_roots(launcher):
    inside_repo = launcher["repo"] / "secrets"
    inside_repo.mkdir(mode=0o700)
    key = inside_repo / "app.pem"
    key.write_text("k\n")
    key.chmod(0o600)
    with pytest.raises(toolchain.VerificationError, match="overlap|disjoint|trust root"):
        _configure(launcher, _claim_arguments(launcher), key_file=key)


def test_operator_prefix_must_differ_from_the_coordination_prefix(launcher):
    with pytest.raises(toolchain.VerificationError, match="separate operator-profile"):
        _configure(
            launcher, _claim_arguments(launcher), operator_prefix=launcher["coordination_prefix"]
        )


def test_minting_commands_require_a_github_https_remote(launcher):
    repo = str(launcher["repo"])
    with pytest.raises(toolchain.VerificationError, match="explicit --remote"):
        _configure(launcher, ["claim", repo])
    with pytest.raises(toolchain.VerificationError, match="invalid remote"):
        _configure(launcher, ["claim", repo, "--remote", "../evil"])
    with pytest.raises(toolchain.VerificationError, match="configured canonical remote"):
        _configure(launcher, ["claim", repo, "--remote", "upstream"])
    _git(launcher["repo"], "remote", "set-url", "origin", "git@github.com:owner/repo.git")
    with pytest.raises(toolchain.VerificationError, match="github.com HTTPS"):
        _configure(launcher, _claim_arguments(launcher))
    _git(launcher["repo"], "remote", "set-url", "origin", "https://gitlab.com/owner/repo.git")
    with pytest.raises(toolchain.VerificationError, match="github.com HTTPS"):
        _configure(launcher, _claim_arguments(launcher))
    _git(launcher["repo"], "remote", "set-url", "origin", "https://github.com/Owner/Repo")
    binding = _configure(launcher, _claim_arguments(launcher))
    assert (binding.owner, binding.repository) == ("Owner", "Repo")


def test_doctor_binding_is_offline_only(launcher):
    # No remote is needed and nothing is minted; the child learns only that a
    # well-formed binding was present.
    _git(launcher["repo"], "remote", "remove", "origin")
    binding = _configure(launcher, ["doctor", str(launcher["repo"])])
    assert binding.mint is False and binding.owner == "" and binding.repository == ""
    assert launcher["environment"]["AGENTIC_CLAIM_AUTHORITY_BINDING"] == "verified-offline"
    assert not any(key.startswith("AGENTIC_CLAIM_AUTHORITY_T") for key in launcher["environment"])


# --- grammar and profile matrix -------------------------------------------


def test_direct_mint_tool_dispatch_is_refused_by_grammar_and_profile(launcher):
    with pytest.raises(toolchain.VerificationError, match="internal mint step"):
        toolchain._require_bound_repo("agentic-claim-authority-mint", ["mint"], launcher["repo"])
    with pytest.raises(toolchain.VerificationError, match="requires the operator"):
        toolchain._require_tool_install_profile("agentic-claim-authority-mint", "coordination")
    with pytest.raises(toolchain.VerificationError, match="requires the coordination"):
        toolchain._require_tool_install_profile("agentic-task", "operator")
    toolchain._require_tool_install_profile("agentic-claim-authority-mint", "operator")


def test_entrypoint_matrix_stays_one_to_one_with_the_mint_tool_under_operator():
    assigned = [
        entrypoint
        for entrypoints in toolchain._INSTALL_PROFILE_ENTRYPOINTS.values()
        for entrypoint in entrypoints
    ]
    assert len(assigned) == len(set(assigned))
    assert set(assigned) == set(toolchain._EXPECTED_CONSOLE_SCRIPTS)
    assert "agentic-claim-authority-mint" in toolchain._INSTALL_PROFILE_ENTRYPOINTS["operator"]
    assert toolchain._INSTALL_PROFILE_ENTRYPOINTS["coordination"] == (
        "agentic-continuity",
        "agentic-task",
    )
    assert toolchain._LAUNCHER_TOOL_PROFILES["agentic-claim-authority-mint"] == "operator"
    assert toolchain._CLAIM_AUTHORITY_MINT_MODULE == "agentic_task.claim_authority_mint"


# --- mint envelope validation and revoke transport -------------------------


def _operator_environment(context) -> dict[str, str]:
    return dict(context["environment"])


def _completed(stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0):
    return subprocess.CompletedProcess(["fake"], returncode, stdout, stderr)


def _binding(context, **overrides) -> toolchain._ClaimAuthorityBinding:
    values = dict(
        app_id=17,
        installation_id=23,
        key_file=context["key_file"],
        operator_prefix=context["operator_prefix"],
        repository_id=123,
        owner="owner",
        repository="repo",
        mint=True,
    )
    values.update(overrides)
    return toolchain._ClaimAuthorityBinding(**values)


def test_mint_runs_the_operator_entrypoint_and_returns_exactly_five_variables(
    launcher, monkeypatch
):
    recorded: list[dict[str, object]] = []

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        recorded.append({"command": command, "environment": environment, "cwd": cwd})
        return _completed(json.dumps(_envelope()).encode())

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    monkeypatch.setattr(toolchain, "_claim_authority_now", lambda: NOW)
    values = toolchain._mint_claim_authority(
        _binding(launcher), repo=launcher["repo"], operator_environment=_operator_environment(launcher)
    )
    assert values == {
        "AGENTIC_CLAIM_AUTHORITY_TOKEN": TOKEN,
        "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID": "123",
        "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_NODE_ID": NODE,
        "AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT": "2026-09-18T09:00:00Z",
        "AGENTIC_CLAIM_AUTHORITY_APP_ID": "17",
    }
    (call,) = recorded
    command = call["command"]
    assert command[0] == launcher["environment"]["AGENTIC_VERIFIED_PYTHON"]
    assert command[1:6] == ["-I", "-S", "-B", "-X", f"pycache_prefix={toolchain._DISABLED_PYCACHE_PREFIX}"]
    assert command[6:8] == ["-c", toolchain._CHILD_BOOTSTRAP_CODE]
    assert command[8] == launcher["environment"]["AGENTIC_VERIFIED_SITE_ROOT"]
    assert command[9:] == [
        "agentic_task.claim_authority_mint",
        "mint",
        "--app-id",
        "17",
        "--installation-id",
        "23",
        "--key-file",
        str(launcher["key_file"]),
        "--owner",
        "owner",
        "--repo",
        "repo",
        "--repository-id",
        "123",
    ]
    assert call["cwd"] == launcher["repo"]
    # The key bytes never appear in the command or the environment.
    assert "fixture" not in " ".join(command)
    assert not any("fixture" in value for value in call["environment"].values())


@pytest.mark.parametrize(
    ("stdout", "returncode", "stderr", "message"),
    [
        (json.dumps(_envelope(repository_id=999)), 0, b"", "another repository"),
        (json.dumps(_envelope(app_id=18)), 0, b"", "another App"),
        (json.dumps(_envelope(token="bad token")), 0, b"", "token is invalid"),
        (json.dumps(_envelope(repository_node_id="x")), 0, b"", "node id is invalid"),
        (json.dumps(_envelope(extra=1)), 0, b"", "unexpected shape"),
        (json.dumps([_envelope()]), 0, b"", "unexpected shape"),
        (json.dumps(_envelope(expires_at="2026-09-18T08:00:00Z")), 0, b"", "outside the token"),
        (json.dumps(_envelope(expires_at="2026-09-18T10:00:00Z")), 0, b"", "outside the token"),
        (json.dumps(_envelope(expires_at="2026-09-18T09:00:00+00:00")), 0, b"", "expiry is invalid"),
        ("not json", 0, b"", "not JSON"),
        ("", 1, b"claim-authority mint failed: github_permission_denied\n", "github_permission_denied"),
    ],
)
def test_mint_envelope_failures_fail_closed_without_the_token(
    launcher, monkeypatch, stdout, returncode, stderr, message
):
    monkeypatch.setattr(
        toolchain,
        "_run_bounded",
        lambda *args, **kwargs: _completed(stdout.encode(), stderr, returncode),
    )
    monkeypatch.setattr(toolchain, "_claim_authority_now", lambda: NOW)
    with pytest.raises(toolchain.VerificationError, match=message) as error:
        toolchain._mint_claim_authority(
            _binding(launcher), repo=launcher["repo"], operator_environment=_operator_environment(launcher)
        )
    assert TOKEN not in str(error.value)


def test_revoke_passes_the_token_on_a_private_descriptor(launcher, monkeypatch):
    seen: dict[str, object] = {}

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        (descriptor,) = pass_fds
        assert command[-3:-1] == ["revoke", "--token-fd"] and command[-1] == str(descriptor)
        seen["token"] = os.read(descriptor, 8192)
        seen["command"] = command
        return _completed()

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    assert toolchain._revoke_claim_authority(
        TOKEN, repo=launcher["repo"], operator_environment=_operator_environment(launcher)
    )
    assert seen["token"] == (TOKEN + "\n").encode()
    assert TOKEN not in " ".join(seen["command"])

    monkeypatch.setattr(toolchain, "_run_bounded", lambda *a, **k: _completed(returncode=1))
    assert not toolchain._revoke_claim_authority(
        TOKEN, repo=launcher["repo"], operator_environment=_operator_environment(launcher)
    )

    def boom(*args, **kwargs):
        raise toolchain.VerificationError("output failed")

    monkeypatch.setattr(toolchain, "_run_bounded", boom)
    assert not toolchain._revoke_claim_authority(
        TOKEN, repo=launcher["repo"], operator_environment=_operator_environment(launcher)
    )


# --- launcher order: profile check, mint, child, revoke ---------------------


def _launcher_arguments(context, *child, extra=()):
    environment = context["environment"]
    return [
        "--repo",
        str(context["repo"]),
        "--operator-prefix",
        environment["AGENTIC_VERIFIED_OPERATOR_PREFIX"],
        "--install-profile",
        "coordination",
        "--runtime-root",
        environment["AGENTIC_VERIFIED_RUNTIME_ROOT"],
        "--git",
        str(GIT),
        "--author-name",
        "Toolchain Test",
        "--author-email",
        "toolchain@example.invalid",
        "--trust-root",
        environment["AGENTIC_VERIFIED_RELEASE_ROOT"],
        "--release-lock",
        environment["AGENTIC_VERIFIED_RELEASE_LOCK_PATH"],
        "--wheel",
        str(context["repo"].parent / "fixture.whl"),
        "--claim-authority-app-id",
        "17",
        "--claim-authority-installation-id",
        "23",
        "--claim-authority-key-file",
        str(context["key_file"]),
        "--claim-authority-operator-prefix",
        str(context["operator_prefix"]),
        "--claim-authority-repository-id",
        "123",
        *extra,
        "agentic-task",
        *child,
    ]


def _fake_verify(context, *, operator_profile_error: str | None):
    calls: list[str] = []
    lock = {"package": {"version": "0.7.2"}}

    def verify(repo, operator_prefix, runtime_root, git, *rest, bootstrap=False, install_profile):
        calls.append(install_profile)
        if install_profile == "operator":
            assert operator_prefix == context["operator_prefix"]
            if operator_profile_error is not None:
                raise toolchain.VerificationError(operator_profile_error)
        else:
            assert install_profile == "coordination"
        return lock, dict(context["environment"])

    return verify, calls


def _git_config_completed(command):
    if "config" in command:
        return _completed(b"https://github.com/owner/repo.git\n")
    return None


def test_receipt_profile_failure_stops_before_any_mint(launcher, monkeypatch, capsys):
    verify, calls = _fake_verify(launcher, operator_profile_error="receipt names coordination")
    monkeypatch.setattr(toolchain, "verify", verify)
    subprocesses: list[list[str]] = []

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        config = _git_config_completed(command)
        if config is not None:
            return config
        subprocesses.append(command)
        pytest.fail("a subprocess ran before the operator receipt was accepted")

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    status = toolchain.main(_launcher_arguments(launcher, "claim", str(launcher["repo"]), "--remote", "origin"))
    assert status == 1
    assert calls == ["coordination", "operator"]
    assert subprocesses == []
    captured = capsys.readouterr()
    assert "requires a verified operator prefix: receipt names coordination" in captured.err


def test_mint_then_child_then_revoke_with_exactly_five_child_variables(launcher, monkeypatch, capsys):
    verify, calls = _fake_verify(launcher, operator_profile_error=None)
    monkeypatch.setattr(toolchain, "verify", verify)
    monkeypatch.setattr(toolchain, "_claim_authority_now", lambda: NOW)
    order: list[str] = []
    child_environment: dict[str, str] = {}

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        config = _git_config_completed(command)
        if config is not None:
            return config
        module = command[9]
        if module == "agentic_task.claim_authority_mint" and command[10] == "mint":
            order.append("mint")
            return _completed(json.dumps(_envelope()).encode())
        if module == "agentic_task.claim_authority_mint" and command[10] == "revoke":
            order.append("revoke")
            (descriptor,) = pass_fds
            assert os.read(descriptor, 8192) == (TOKEN + "\n").encode()
            return _completed()
        assert module == "agentic_task.cli"
        order.append("child")
        child_environment.update(environment)
        return _completed(b"0001\n")

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    status = toolchain.main(_launcher_arguments(launcher, "claim", str(launcher["repo"]), "--remote", "origin"))
    assert status == 0
    assert calls == ["coordination", "operator"]
    assert order == ["mint", "child", "revoke"]
    claim_keys = {key for key in child_environment if key.startswith("AGENTIC_CLAIM_AUTHORITY_")}
    assert claim_keys == set(toolchain._CLAIM_AUTHORITY_ENVIRONMENT_KEYS)
    assert child_environment["AGENTIC_CLAIM_AUTHORITY_TOKEN"] == TOKEN
    assert not any(key.startswith("AGENTIC_GITHUB_") for key in child_environment)
    assert str(launcher["key_file"]) not in child_environment.values()
    assert capsys.readouterr().out == "0001\n"


def test_revoke_runs_even_when_the_child_fails(launcher, monkeypatch, capsys):
    verify, _ = _fake_verify(launcher, operator_profile_error=None)
    monkeypatch.setattr(toolchain, "verify", verify)
    monkeypatch.setattr(toolchain, "_claim_authority_now", lambda: NOW)
    order: list[str] = []

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        config = _git_config_completed(command)
        if config is not None:
            return config
        if command[10] == "mint":
            order.append("mint")
            return _completed(json.dumps(_envelope()).encode())
        if command[10] == "revoke":
            order.append("revoke")
            return _completed(returncode=1)
        order.append("child")
        raise toolchain.VerificationError("trusted subprocess output exceeded limit")

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    status = toolchain.main(_launcher_arguments(launcher, "claim", str(launcher["repo"]), "--remote", "origin"))
    assert status == 1
    assert order == ["mint", "child", "revoke"]
    err = capsys.readouterr().err
    assert "exceeded limit" in err and "revocation failed" in err


def test_doctor_with_binding_never_mints_and_authority_is_refused(launcher, monkeypatch, capsys):
    verify, calls = _fake_verify(launcher, operator_profile_error="must not be reached")
    monkeypatch.setattr(toolchain, "verify", verify)
    seen: dict[str, str] = {}

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        assert command[9] == "agentic_task.cli"
        seen.update(environment)
        return _completed(b"ok\n")

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    assert toolchain.main(_launcher_arguments(launcher, "doctor", str(launcher["repo"]))) == 0
    assert calls == ["coordination"]
    assert seen["AGENTIC_CLAIM_AUTHORITY_BINDING"] == "verified-offline"
    assert "AGENTIC_CLAIM_AUTHORITY_TOKEN" not in seen

    status = toolchain.main(
        _launcher_arguments(launcher, "authority", str(launcher["repo"]), "--remote", "origin")
    )
    assert status == 1
    assert "accepted only for" in capsys.readouterr().err


# --- the mint entrypoint module itself ---------------------------------------


@pytest.fixture
def verified_mode(launcher, monkeypatch):
    monkeypatch.setenv("AGENTIC_VERIFIED_MODE", "1")
    monkeypatch.setenv("AGENTIC_VERIFIED_REPO", str(launcher["repo"]))
    return launcher


def test_mint_module_refuses_outside_the_launcher(launcher, monkeypatch, capsys):
    monkeypatch.delenv("AGENTIC_VERIFIED_MODE", raising=False)
    status = mint.main(
        ["mint", "--app-id", "17", "--installation-id", "23", "--key-file", str(launcher["key_file"]),
         "--owner", "owner", "--repo", "repo", "--repository-id", "123"]
    )
    assert status == 1
    captured = capsys.readouterr()
    assert "only under the verified launcher" in captured.err and captured.out == ""


def test_mint_module_prints_the_envelope_and_only_the_envelope(verified_mode, monkeypatch, capsys):
    import agentic_task.github_app as github_app

    constructed: dict[str, object] = {}

    class FakeTransport:
        def __init__(self, **kwargs):
            constructed.update(kwargs)

        def mint_claim_authority_token(self):
            return _envelope()

    monkeypatch.setattr(github_app, "GitHubAppTransport", FakeTransport)
    key = verified_mode["key_file"]
    status = mint.main(
        ["mint", "--app-id", "17", "--installation-id", "23", "--key-file", str(key),
         "--owner", "owner", "--repo", "repo", "--repository-id", "123"]
    )
    assert status == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == _envelope() and captured.out.count("\n") == 1
    assert captured.err == ""
    assert constructed["access_profile"] == "claim-authority"
    assert constructed["private_key_pem"] == key.read_bytes()
    assert (constructed["owner"], constructed["repository"], constructed["repository_id"]) == (
        "owner",
        "repo",
        123,
    )
    assert (constructed["app_id"], constructed["installation_id"]) == (17, 23)


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (GitHubError("github_permission_denied"), "failed: github_permission_denied"),
        (ValueError("invalid GitHub repository owner"), "binding is invalid"),
    ],
)
def test_mint_module_failures_are_redacted(verified_mode, monkeypatch, capsys, failure, message):
    import agentic_task.github_app as github_app

    class FakeTransport:
        def __init__(self, **kwargs):
            if isinstance(failure, ValueError):
                raise failure

        def mint_claim_authority_token(self):
            raise failure

    monkeypatch.setattr(github_app, "GitHubAppTransport", FakeTransport)
    status = mint.main(
        ["mint", "--app-id", "17", "--installation-id", "23", "--key-file",
         str(verified_mode["key_file"]), "--owner", "owner", "--repo", "repo",
         "--repository-id", "123"]
    )
    assert status == 1
    captured = capsys.readouterr()
    assert message in captured.err and captured.out == "" and TOKEN not in captured.err


def test_mint_module_rejects_unreadable_or_symlinked_key(verified_mode, capsys):
    missing = verified_mode["credential_root"] / "missing.pem"
    status = mint.main(
        ["mint", "--app-id", "17", "--installation-id", "23", "--key-file", str(missing),
         "--owner", "owner", "--repo", "repo", "--repository-id", "123"]
    )
    assert status == 1 and "unreadable" in capsys.readouterr().err
    link = verified_mode["credential_root"] / "link.pem"
    link.symlink_to(verified_mode["key_file"])
    status = mint.main(
        ["mint", "--app-id", "17", "--installation-id", "23", "--key-file", str(link),
         "--owner", "owner", "--repo", "repo", "--repository-id", "123"]
    )
    assert status == 1 and "unreadable" in capsys.readouterr().err


def test_mint_module_revoke_reads_the_descriptor_and_never_the_key(verified_mode, monkeypatch):
    import agentic_task.github_app as github_app

    revoked: list[str] = []
    monkeypatch.setattr(github_app, "revoke_claim_authority_token", lambda token: revoked.append(token))
    read_fd, write_fd = os.pipe()
    os.write(write_fd, (TOKEN + "\n").encode())
    os.close(write_fd)
    assert mint.main(["revoke", "--token-fd", str(read_fd)]) == 0
    assert revoked == [TOKEN]

    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"not a token!\n")
    os.close(write_fd)
    assert mint.main(["revoke", "--token-fd", str(read_fd)]) == 1
    assert revoked == [TOKEN]


def test_mint_module_imports_the_app_transport_only_inside_operations():
    # The operator profile's smoke run imports this module; the App transport
    # and its lazy jwt/cryptography imports are reached only from mint/revoke,
    # so a plain import pulls in nothing beyond the stdlib and the error type.
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(mint))
    top_level = {
        node.module
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("agentic_task")
    }
    assert top_level == {"agentic_task.github_integration"}
    assert callable(mint.main)
