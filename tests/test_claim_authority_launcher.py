"""Launcher binding and mint step for the App-backed claim authority (spec §5, §9).

The coordination child never sees the App key: the launcher validates the
binding offline, then runs every claim-authority step through the *operator*
prefix's own launcher, because ``verify()`` can only authenticate the runtime
it was loaded from. These tests drive that boundary: the byte-identity
contract on that launcher, its argv, a real subprocess run of the new
``claim-authority verify`` operation, and the mint/child/revoke order with the
bounded runner faked. The fresh-prefix matrix against real installs is release
verification, as for 0.7.1.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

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
KEY_SENTINEL = "s3cr3t-key-material-never-leaves-the-operator-prefix"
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
    key_file.write_text(f"-----BEGIN PRIVATE KEY-----\n{KEY_SENTINEL}\n-----END PRIVATE KEY-----\n")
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
        common_arguments=_common_arguments(context),
    )
    values.update(overrides)
    return toolchain._configure_claim_authority(context["environment"], **values)


def _common_arguments(context) -> tuple[str, ...]:
    """The launcher arguments every claim-authority step carries."""
    environment = context["environment"]
    return (
        "--repo",
        str(context["repo"]),
        "--operator-prefix",
        str(context["operator_prefix"]),
        "--runtime-root",
        environment["AGENTIC_VERIFIED_RUNTIME_ROOT"],
        "--git",
        str(GIT),
        "--author-name",
        "Toolchain Test",
        "--author-email",
        "toolchain@example.invalid",
        "--wheel",
        str(context["repo"].parent / "fixture.whl"),
        "--trust-root",
        environment["AGENTIC_VERIFIED_RELEASE_ROOT"],
        "--release-lock",
        environment["AGENTIC_VERIFIED_RELEASE_LOCK_PATH"],
    )


def _claim_arguments(context) -> list[str]:
    return ["claim", str(context["repo"]), "--remote", "origin"]


def _fake_operator_runner(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
    """Answer the remote-URL read for real; accept every operator step."""
    if "config" in command:
        return _completed(b"https://github.com/owner/repo.git\n")
    return _completed(b"claim-authority operator runtime verified\n")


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


def test_binding_is_accepted_for_four_commands_only(launcher, monkeypatch):
    repo = str(launcher["repo"])
    _install_operator_launcher(launcher)
    monkeypatch.setattr(toolchain, "_run_bounded", _fake_operator_runner)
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


def test_doctor_binding_is_offline_only(launcher, monkeypatch):
    # No remote is needed and nothing is minted; the child learns only that a
    # verified operator installation was present.
    _install_operator_launcher(launcher)
    monkeypatch.setattr(toolchain, "_run_bounded", _fake_operator_runner)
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


# --- the operator prefix is verified in its own runtime ---------------------
#
# verify() authenticates the runtime it was loaded from, so this process cannot
# verify a second prefix at all: the first review of this PR reproduced exactly
# that. The mint therefore runs through the operator prefix's own launcher,
# which must be byte-identical to the running one.


def _install_operator_launcher(context, *, content: bytes | None = None) -> Path:
    """Put a copy of this release's launcher inside the operator prefix."""
    site = (
        context["operator_prefix"]
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
        / "agentic_task"
    )
    site.mkdir(parents=True, exist_ok=True)
    script = site / Path(toolchain.__file__).name
    script.write_bytes(
        content if content is not None else Path(toolchain.__file__).read_bytes()
    )
    return script


def test_operator_launcher_must_be_this_release_byte_for_byte(launcher):
    with pytest.raises(toolchain.VerificationError, match="no verified installation"):
        toolchain._operator_launcher(launcher["operator_prefix"])
    script = _install_operator_launcher(launcher)
    assert toolchain._operator_launcher(launcher["operator_prefix"]) == script
    script.write_bytes(Path(toolchain.__file__).read_bytes() + b"# drift\n")
    with pytest.raises(toolchain.VerificationError, match="different verified launcher"):
        toolchain._operator_launcher(launcher["operator_prefix"])
    script.unlink()
    script.symlink_to(Path(toolchain.__file__))
    with pytest.raises(toolchain.VerificationError, match="unreadable|different"):
        toolchain._operator_launcher(launcher["operator_prefix"])


def test_only_the_operator_copy_is_audited_through_the_trusted_chain(launcher, monkeypatch):
    """The running file is trusted because it is running.

    Auditing its own directory chain imposed a filesystem layout that has
    nothing to do with the property under test, and refused on any host whose
    checkout sits under a directory the chain rejects — which is how CI, not
    this machine, first failed.
    """
    _install_operator_launcher(launcher)
    audited: list[str] = []
    real_chain = toolchain._open_directory_chain

    def recording(path, label):
        audited.append(os.fspath(path))
        return real_chain(path, label)

    monkeypatch.setattr(toolchain, "_open_directory_chain", recording)
    toolchain._operator_launcher(launcher["operator_prefix"])
    assert audited == [
        os.fspath(
            launcher["operator_prefix"]
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
            / "agentic_task"
        )
    ]
    assert os.fspath(Path(toolchain.__file__).resolve().parent) not in audited


def test_operator_step_runs_that_launcher_with_the_shared_arguments(launcher, monkeypatch):
    _install_operator_launcher(launcher)
    binding = _configure(launcher, _claim_arguments(launcher))
    seen: dict[str, object] = {}

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        seen.update(command=command, environment=environment, cwd=cwd, pass_fds=pass_fds)
        return _completed(b"{}")

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    toolchain._run_operator_launcher(
        binding, "verify", "--extra", repo=launcher["repo"], max_bytes=1024, timeout=30
    )
    command = seen["command"]
    assert command[0] == sys.executable
    assert tuple(command[1:6]) == toolchain._OPERATOR_LAUNCHER_FLAGS
    assert Path(command[6]) == _install_operator_launcher(launcher)
    assert command[7:9] == ["claim-authority", "verify"]
    assert tuple(command[9:-1]) == binding.common_arguments and command[-1] == "--extra"
    assert seen["cwd"] == launcher["repo"]
    # The operator launcher's own process gets no ambient AGENTIC_* state.
    assert not any(key.startswith("AGENTIC") for key in seen["environment"])
    assert seen["environment"]["PATH"] == "/usr/bin:/bin"


@pytest.mark.parametrize("flags", [toolchain._OPERATOR_LAUNCHER_FLAGS, ("-I", "-B")])
def test_the_flags_we_pass_satisfy_the_verifier_startup_invariant(flags):
    """The positive startup path, run for real.

    The first implementation omitted ``-S``. Every operator verify, mint and
    revoke would have failed ``_verify_runtime``'s own startup check, and the
    subprocess test did not catch it because it only asserted a refusal —
    which it got, for the wrong reason. This calls the verifier's own
    predicate in a subprocess started with the exact flags the launcher uses.
    """
    base_python = getattr(sys, "_base_executable", None) or sys.executable
    probe = (
        "import sys;"
        f"sys.path.insert(0, {str(Path(toolchain.__file__).parents[1])!r});"
        "from agentic_task.verified_toolchain import _verified_startup_problem as p;"
        "print(p() or 'ok')"
    )
    completed = subprocess.run(
        [base_python, *flags, "-c", probe], capture_output=True, text=True, timeout=120
    )
    assert completed.returncode == 0, completed.stderr
    if flags == toolchain._OPERATOR_LAUNCHER_FLAGS:
        assert completed.stdout.strip() == "ok"
    else:
        assert "-I -S -B" in completed.stdout


def test_claim_authority_operation_refuses_a_prefix_that_is_not_an_installation(launcher):
    """A real subprocess: the empty-prefix case the review reproduced."""
    script = _install_operator_launcher(launcher)
    completed = subprocess.run(
        [
            sys.executable,
            str(script),
            "claim-authority",
            "verify",
            *_common_arguments(launcher),
        ],
        capture_output=True,
        text=True,
        cwd=launcher["repo"],
        timeout=300,
    )
    assert completed.returncode == 1, completed.stdout
    assert "claim-authority operator runtime refused" in completed.stderr
    assert completed.stdout == ""


def test_claim_authority_operation_verifies_the_operator_profile_then_stops(launcher, monkeypatch):
    calls: list[dict[str, object]] = []

    def fake_verify(repo, operator_prefix, runtime_root, git, *rest, bootstrap=False, install_profile):
        calls.append({"prefix": operator_prefix, "profile": install_profile, "repo": repo})
        return {"package": {"version": "0.7.2"}}, dict(launcher["environment"])

    monkeypatch.setattr(toolchain, "verify", fake_verify)
    monkeypatch.setattr(
        toolchain, "_run_bounded", lambda *a, **k: pytest.fail("verify must not run a child")
    )
    status = toolchain._claim_authority_operation(["verify", *_common_arguments(launcher)])
    assert status == 0
    assert calls == [
        {
            "prefix": launcher["operator_prefix"],
            "profile": "operator",
            "repo": launcher["repo"],
        }
    ]


@pytest.mark.parametrize("operation", ["mint", "revoke"])
def test_claim_authority_operation_runs_the_mint_module_after_verification(
    launcher, monkeypatch, operation
):
    order: list[str] = []

    def fake_verify(*args, install_profile, **kwargs):
        order.append(f"verify:{install_profile}")
        return {"package": {"version": "0.7.2"}}, dict(launcher["environment"])

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        order.append("child")
        assert command[9] == "agentic_task.claim_authority_mint"
        assert command[10] == operation
        if operation == "mint":
            assert command[11:] == [
                "--app-id", "17", "--installation-id", "23",
                "--key-file", str(launcher["key_file"]),
                "--owner", "owner", "--repo", "repo", "--repository-id", "123",
            ]
        else:
            assert command[11:] == ["--token-fd", "9"] and pass_fds == (9,)
        return _completed(json.dumps(_envelope()).encode() if operation == "mint" else b"")

    monkeypatch.setattr(toolchain, "verify", fake_verify)
    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    extra = (
        [
            "--app-id", "17", "--installation-id", "23",
            "--key-file", str(launcher["key_file"]),
            "--owner", "owner", "--repository", "repo", "--repository-id", "123",
        ]
        if operation == "mint"
        else ["--token-fd", "9"]
    )
    status = toolchain._claim_authority_operation([operation, *_common_arguments(launcher), *extra])
    assert status == 0 and order == ["verify:operator", "child"]


def test_claim_authority_operation_requires_its_own_arguments(launcher, monkeypatch):
    monkeypatch.setattr(
        toolchain,
        "verify",
        lambda *a, install_profile, **k: ({"package": {"version": "0.7.2"}}, dict(launcher["environment"])),
    )
    monkeypatch.setattr(
        toolchain, "_run_bounded", lambda *a, **k: pytest.fail("no child without arguments")
    )
    assert toolchain._claim_authority_operation(["mint", *_common_arguments(launcher)]) == 1
    assert toolchain._claim_authority_operation(["revoke", *_common_arguments(launcher)]) == 1


# --- mint envelope validation and revoke transport -------------------------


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
        common_arguments=_common_arguments(context),
    )
    values.update(overrides)
    return toolchain._ClaimAuthorityBinding(**values)


def test_mint_returns_exactly_five_variables_and_never_the_key(launcher, monkeypatch):
    _install_operator_launcher(launcher)
    seen: dict[str, object] = {}

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        seen.update(command=command, environment=environment)
        return _completed(json.dumps(_envelope()).encode())

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    monkeypatch.setattr(toolchain, "_claim_authority_now", lambda: NOW)
    values = toolchain._mint_claim_authority(_binding(launcher), repo=launcher["repo"])
    assert values == {
        "AGENTIC_CLAIM_AUTHORITY_TOKEN": TOKEN,
        "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID": "123",
        "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_NODE_ID": NODE,
        "AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT": "2026-09-18T09:00:00Z",
        "AGENTIC_CLAIM_AUTHORITY_APP_ID": "17",
    }
    command = seen["command"]
    assert command[7:9] == ["claim-authority", "mint"]
    assert KEY_SENTINEL not in " ".join(command)
    assert not any(KEY_SENTINEL in value for value in seen["environment"].values())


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
    _install_operator_launcher(launcher)
    monkeypatch.setattr(
        toolchain,
        "_run_bounded",
        lambda *args, **kwargs: _completed(stdout.encode(), stderr, returncode),
    )
    monkeypatch.setattr(toolchain, "_claim_authority_now", lambda: NOW)
    with pytest.raises(toolchain.VerificationError, match=message) as error:
        toolchain._mint_claim_authority(_binding(launcher), repo=launcher["repo"])
    assert TOKEN not in str(error.value)


def test_revoke_passes_the_token_on_a_private_descriptor(launcher, monkeypatch):
    _install_operator_launcher(launcher)
    seen: dict[str, object] = {}

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        (descriptor,) = pass_fds
        assert command[7:9] == ["claim-authority", "revoke"]
        assert command[-2:] == ["--token-fd", str(descriptor)]
        seen["token"] = os.read(descriptor, 8192)
        seen["command"] = command
        return _completed()

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    assert toolchain._revoke_claim_authority(_binding(launcher), TOKEN, repo=launcher["repo"])
    assert seen["token"] == (TOKEN + "\n").encode()
    assert TOKEN not in " ".join(seen["command"])

    monkeypatch.setattr(toolchain, "_run_bounded", lambda *a, **k: _completed(returncode=1))
    assert not toolchain._revoke_claim_authority(_binding(launcher), TOKEN, repo=launcher["repo"])

    def boom(*args, **kwargs):
        raise toolchain.VerificationError("output failed")

    monkeypatch.setattr(toolchain, "_run_bounded", boom)
    assert not toolchain._revoke_claim_authority(_binding(launcher), TOKEN, repo=launcher["repo"])


# --- doctor verifies the operator installation offline ----------------------


def test_doctor_marker_requires_a_verified_operator_installation(launcher, monkeypatch):
    _install_operator_launcher(launcher)
    calls: list[list[str]] = []

    def refusing(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        calls.append(command)
        return _completed(b"", b"claim-authority operator runtime refused: receipt absent\n", 1)

    monkeypatch.setattr(toolchain, "_run_bounded", refusing)
    with pytest.raises(toolchain.VerificationError, match="not a verified operator installation"):
        _configure(launcher, ["doctor", str(launcher["repo"])])
    assert [command[7:9] for command in calls] == [["claim-authority", "verify"]]
    assert "AGENTIC_CLAIM_AUTHORITY_BINDING" not in launcher["environment"]

    monkeypatch.setattr(
        toolchain,
        "_run_bounded",
        lambda *a, **k: _completed(b"claim-authority operator runtime verified\n"),
    )
    binding = _configure(launcher, ["doctor", str(launcher["repo"])])
    assert binding.mint is False
    assert launcher["environment"]["AGENTIC_CLAIM_AUTHORITY_BINDING"] == "verified-offline"
    assert not any(key.startswith("AGENTIC_CLAIM_AUTHORITY_T") for key in launcher["environment"])


# --- launcher order: verify in the operator runtime, mint, child, revoke -----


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


def _coordination_verify(context):
    lock = {"package": {"version": "0.7.2"}}

    def verify(repo, operator_prefix, runtime_root, git, *rest, bootstrap=False, install_profile):
        assert install_profile == "coordination"
        assert operator_prefix == Path(context["environment"]["AGENTIC_VERIFIED_OPERATOR_PREFIX"])
        return lock, dict(context["environment"])

    return verify


def test_operator_refusal_stops_before_the_child(launcher, monkeypatch, capsys):
    _install_operator_launcher(launcher)
    monkeypatch.setattr(toolchain, "verify", _coordination_verify(launcher))
    seen: list[str] = []

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        if "config" in command:
            return _completed(b"https://github.com/owner/repo.git\n")
        seen.append(command[8] if len(command) > 8 else command[-1])
        if command[7:9] == ["claim-authority", "mint"]:
            return _completed(b"", b"claim-authority operator runtime refused: wrong profile\n", 1)
        pytest.fail("the coordination child must not run")

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    status = toolchain.main(
        _launcher_arguments(launcher, "claim", str(launcher["repo"]), "--remote", "origin")
    )
    assert status == 1 and seen == ["mint"]
    assert "requires a verified operator prefix: claim-authority mint failed" in capsys.readouterr().err


def test_mint_then_child_then_revoke_with_exactly_five_child_variables(launcher, monkeypatch, capsys):
    _install_operator_launcher(launcher)
    monkeypatch.setattr(toolchain, "verify", _coordination_verify(launcher))
    monkeypatch.setattr(toolchain, "_claim_authority_now", lambda: NOW)
    order: list[str] = []
    child_environment: dict[str, str] = {}

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        if "config" in command:
            return _completed(b"https://github.com/owner/repo.git\n")
        if command[7:9] == ["claim-authority", "mint"]:
            order.append("mint")
            return _completed(json.dumps(_envelope()).encode())
        if command[7:9] == ["claim-authority", "revoke"]:
            order.append("revoke")
            (descriptor,) = pass_fds
            assert os.read(descriptor, 8192) == (TOKEN + "\n").encode()
            return _completed()
        assert command[9] == "agentic_task.cli"
        order.append("child")
        child_environment.update(environment)
        return _completed(b"0001\n")

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    status = toolchain.main(
        _launcher_arguments(launcher, "claim", str(launcher["repo"]), "--remote", "origin")
    )
    assert status == 0
    assert order == ["mint", "child", "revoke"]
    claim_keys = {key for key in child_environment if key.startswith("AGENTIC_CLAIM_AUTHORITY_")}
    assert claim_keys == set(toolchain._CLAIM_AUTHORITY_ENVIRONMENT_KEYS)
    assert child_environment["AGENTIC_CLAIM_AUTHORITY_TOKEN"] == TOKEN
    assert not any(key.startswith("AGENTIC_GITHUB_") for key in child_environment)
    assert str(launcher["key_file"]) not in child_environment.values()
    assert capsys.readouterr().out == "0001\n"


def test_revoke_runs_even_when_the_child_fails(launcher, monkeypatch, capsys):
    _install_operator_launcher(launcher)
    monkeypatch.setattr(toolchain, "verify", _coordination_verify(launcher))
    monkeypatch.setattr(toolchain, "_claim_authority_now", lambda: NOW)
    order: list[str] = []

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        if "config" in command:
            return _completed(b"https://github.com/owner/repo.git\n")
        if command[7:9] == ["claim-authority", "mint"]:
            order.append("mint")
            return _completed(json.dumps(_envelope()).encode())
        if command[7:9] == ["claim-authority", "revoke"]:
            order.append("revoke")
            return _completed(returncode=1)
        order.append("child")
        raise toolchain.VerificationError("trusted subprocess output exceeded limit")

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    status = toolchain.main(
        _launcher_arguments(launcher, "claim", str(launcher["repo"]), "--remote", "origin")
    )
    assert status == 1 and order == ["mint", "child", "revoke"]
    err = capsys.readouterr().err
    assert "exceeded limit" in err and "revocation failed" in err


def test_doctor_never_mints_and_authority_is_refused(launcher, monkeypatch, capsys):
    _install_operator_launcher(launcher)
    monkeypatch.setattr(toolchain, "verify", _coordination_verify(launcher))
    seen: dict[str, str] = {}
    operations: list[str] = []

    def fake_run(command, *, environment, max_bytes, timeout=5, pass_fds=(), cwd=None):
        if command[7:8] == ["claim-authority"]:
            operations.append(command[8])
            return _completed(b"claim-authority operator runtime verified\n")
        assert command[9] == "agentic_task.cli"
        seen.update(environment)
        return _completed(b"ok\n")

    monkeypatch.setattr(toolchain, "_run_bounded", fake_run)
    assert toolchain.main(_launcher_arguments(launcher, "doctor", str(launcher["repo"]))) == 0
    assert operations == ["verify"]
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
