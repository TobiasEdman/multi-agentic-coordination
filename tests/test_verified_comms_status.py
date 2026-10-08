"""Verified admission reaches the existing read-only status consumer unchanged."""

from datetime import datetime, timezone
import builtins
import fcntl
import io
import json
import os
from pathlib import Path
import socket
import subprocess

import pytest
from typer.testing import CliRunner

from agentic_task import comms_protocol as protocol
from agentic_task import continuity
from agentic_task import verified_toolchain as toolchain
from agentic_task.cli import app
from agentic_task.verified_context import VerifiedContextError
from tests.test_installed_review_resources import (
    _activate_verified_environment, _git, _repository, _synthetic_published_lock,
    _verified_environment,
)


def _record(event="registered"):
    value = {
        "schema_version": "1", "kind": "expectation", "event": event,
        "expectation_id": "local-review", "from_runtime": "codex",
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    if event == "registered":
        value.update(work_object="Example/project#7", addressee_runtime="claude",
                     what="Review the synthetic object")
    elif event == "addressed":
        value["from_runtime"] = "claude"
    return value


@pytest.fixture
def context(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "--detach", str(linked), "HEAD")
    state = tmp_path / "continuity"
    monkeypatch.setattr(protocol, "CONTINUITY_ROOT", state)
    identity = continuity.repository_identity(repo)
    ledger = protocol.ledger_path(state, identity["key"])
    return repo, linked, ledger


def _invoke(repo, monkeypatch):
    # Both checks are production code: admission is not simulated by Typer.
    assert toolchain._require_bound_repo(
        "agentic-task", ["comms", "status", str(repo)], repo,
    ) is False, "status must not acquire service credentials"
    _activate_verified_environment(monkeypatch, _verified_environment(repo))
    return CliRunner().invoke(app, ["comms", "status", str(repo)])


@pytest.mark.parametrize("arguments", [
    ["comms"], ["comms", "status"], ["comms", "status", "REPO", "extra"],
    ["comms", "status", "REPO", "--help"],
    ["comms", "status", "REPO", "--repo", "REPO"],
    ["comms", "status", "--", "REPO"],
    ["comms", "--help", "REPO"], ["comms", "sta", "REPO"],
    ["comms", "record", "REPO"],
    ["comms", "record", "REPO", "--initialize"],
    *[["comms", "consumer", command, "REPO"] for command in (
        "status", "initialize", "bind", "accept", "begin", "observe", "reconcile",
    )],
    ["author", "comment", "REPO"], ["author", "pr", "REPO"],
    ["integrate", "REPO"],
])
def test_other_argv_is_refused_before_verification_or_child(monkeypatch, arguments):
    repo = Path("/bound/repository")
    arguments = [str(repo) if part == "REPO" else part for part in arguments]

    def unexpected(*args, **kwargs):
        pytest.fail("invalid argv reached verification or child execution")

    monkeypatch.setattr(toolchain, "verify", unexpected)
    monkeypatch.setattr(subprocess, "run", unexpected)
    assert toolchain.main([
        "--repo", str(repo), "--operator-prefix", "/operator",
        "--install-profile", "coordination",
        "--runtime-root", "/runtime", "--git", "/runtime/git",
        "--wheel", "/release/package.whl", "--trust-root", "/release",
        "--release-lock", "/release/lock.json", "--author-name", "Fixture",
        "--author-email", "fixture@example.invalid", "agentic-task", "--", *arguments,
    ]) == 1


@pytest.mark.parametrize("candidate", ["/other", ".", "repo", "/bound/repository/",
                                        "/bound/repository/../repository"])
def test_repository_binding_is_exact(candidate):
    with pytest.raises(toolchain.VerificationError, match="verified absolute --repo"):
        toolchain._require_bound_repo(
            "agentic-task", ["comms", "status", candidate], Path("/bound/repository"),
        )


@pytest.mark.parametrize("present", [False, True])
def test_main_forwards_exact_status_and_propagates_consumer_exit(context, monkeypatch, present):
    repo, _linked, ledger = context
    if present:
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps(_record()) + "\n")
    monkeypatch.setenv("AGENTIC_GITHUB_TOKEN", "synthetic-must-not-survive")
    environment = _verified_environment(repo)
    lock = _synthetic_published_lock()
    calls = []

    def verify(*args, **kwargs):
        assert args[0] == repo
        assert kwargs["install_profile"] == "coordination"
        assert kwargs["bootstrap"] is False
        return lock, environment

    def transport(argv, *, cwd, environment, **kwargs):
        # Replace only the immutable-wheel/process boundary. The production
        # launcher still builds argv/environment and the real CLI consumes it.
        assert cwd == repo
        assert argv[0] == environment["AGENTIC_VERIFIED_PYTHON"]
        assert argv[1:4] == ["-I", "-S", "-B"]
        assert argv[7] == toolchain._CHILD_BOOTSTRAP_CODE
        assert argv[8:] == [environment["AGENTIC_VERIFIED_SITE_ROOT"],
                            "agentic_task.cli", "comms", "status", str(repo)]
        assert not any(name.startswith(("AGENTIC_GITHUB_", "AGENTIC_CLAIM_AUTHORITY_",
                                        "AGENTIC_GOVERNANCE_")) for name in environment)
        _activate_verified_environment(monkeypatch, environment)
        result = CliRunner().invoke(app, argv[10:])
        calls.append(result)
        return subprocess.CompletedProcess(argv, result.exit_code, result.output.encode(), b"")

    def forbidden(*args, **kwargs):
        pytest.fail("status attempted to mint a claim credential")

    monkeypatch.setattr(toolchain, "verify", verify)
    monkeypatch.setattr(toolchain, "_run_bounded", transport)
    monkeypatch.setattr(toolchain, "_mint_claim_authority", forbidden)
    assert toolchain.main([
        "--repo", str(repo), "--operator-prefix", environment["AGENTIC_VERIFIED_OPERATOR_PREFIX"],
        "--install-profile", "coordination", "--runtime-root", environment["AGENTIC_VERIFIED_RUNTIME_ROOT"],
        "--git", "/usr/bin/git", "--wheel", "/release/package.whl",
        "--trust-root", environment["AGENTIC_VERIFIED_RELEASE_ROOT"],
        "--release-lock", "/release/lock.json", "--author-name", "Fixture",
        "--author-email", "fixture@example.invalid", "agentic-task", "--", "comms", "status", str(repo),
    ]) == (0 if present else 2)
    assert len(calls) == 1
    value = json.loads(calls[0].output)
    assert value["ledger_state"] == ("present" if present else "missing")
    assert value["authority"] == "local-coordination-only"


def _snapshot(root):
    return {
        str(p.relative_to(root)): (
            p.stat().st_ino, p.stat().st_mode, p.stat().st_mtime_ns,
            p.read_bytes() if p.is_file() else None,
        ) for p in root.rglob("*")
    }


def _forbid_effects(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("read-only status attempted a side effect")

    for obj, name in [(Path, "mkdir"), (os, "mkdir"), (fcntl, "flock"),
                      (socket.socket, "connect"), (socket, "create_connection"),
                      (protocol, "ledger_write_lock"), (continuity, "send_message")]:
        monkeypatch.setattr(obj, name, forbidden)
    run = subprocess.run
    commands = []

    def read_git_only(argv, **kwargs):
        assert argv[0] == "/usr/bin/git"
        assert argv[1] == "-C"
        assert argv[3:] in (["rev-parse", "--show-toplevel"],
                            ["rev-parse", "--path-format=absolute", "--git-common-dir"])
        commands.append(argv)
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", read_git_only)
    for module in (builtins, io):
        original = module.open

        def read_only(file, mode="r", *args, _open=original, **kwargs):
            assert not any(flag in mode for flag in "wax+")
            if isinstance(file, (str, os.PathLike)):
                assert "secrets" not in Path(file).parts
                assert Path(file).name != ".env"
            return _open(file, mode, *args, **kwargs)

        monkeypatch.setattr(module, "open", read_only)
    original_os_open = os.open

    def read_descriptor(path, flags, *args, **kwargs):
        assert not flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND)
        return original_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", read_descriptor)
    # The wrapper preserves the real open(dir_fd=...) implementation. Keep
    # capability discovery accurate while recording/restricting its effects.
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {read_descriptor})
    return commands


@pytest.mark.parametrize("history", [None, b"", b" \n", b'{"partial":', b"\xff",
                                    b'{"schema_version":"1"}\n'])
def test_unknown_history_keeps_exit_two_without_effects(context, tmp_path, monkeypatch, history):
    repo, _linked, ledger = context
    if history is not None:
        ledger.parent.mkdir(parents=True)
        ledger.write_bytes(history)
    _activate_verified_environment(monkeypatch, _verified_environment(repo))
    assert toolchain._require_bound_repo("agentic-task", ["comms", "status", str(repo)], repo) is False
    before = _snapshot(tmp_path)
    with monkeypatch.context() as guard:
        commands = _forbid_effects(guard)
        result = CliRunner().invoke(app, ["comms", "status", str(repo)])
    assert result.exit_code == 2, (result.output, result.exception)
    assert len(commands) == 2
    assert _snapshot(tmp_path) == before
    if history in (None, b""):
        value = json.loads(result.output)
        assert value["ledger_state"] == ("missing" if history is None else "empty")
        assert value["watermark"] is None
        assert value["authority"] == "local-coordination-only"
    else:
        assert "present" not in result.output


@pytest.mark.parametrize("resolved", [False, True])
def test_nonempty_history_is_observation_without_effects(context, tmp_path, monkeypatch, resolved):
    repo, _linked, ledger = context
    records = [_record()]
    if resolved:
        records.extend([_record("addressed"), _record("resolved")])
    ledger.parent.mkdir(parents=True)
    ledger.write_text("".join(json.dumps(r) + "\n" for r in records))
    _activate_verified_environment(monkeypatch, _verified_environment(repo))
    assert toolchain._require_bound_repo("agentic-task", ["comms", "status", str(repo)], repo) is False
    before = _snapshot(tmp_path)
    with monkeypatch.context() as guard:
        commands = _forbid_effects(guard)
        result = CliRunner().invoke(app, ["comms", "status", str(repo)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert len(commands) == 2
    assert _snapshot(tmp_path) == before
    value = json.loads(result.output)
    assert value["authority"] == "local-coordination-only"
    assert value["record_count"] == len(records)
    row = value["expectations"][0]
    assert row["completion_verified"] is False
    assert row["state"] == ("resolved" if resolved else "registered")
    assert row["next_runtime"] == (None if resolved else "claude")


def test_separate_verified_worktrees_observe_same_repository_history(context, monkeypatch):
    repo, linked, ledger = context
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps(_record()) + "\n")
    first = _invoke(repo, monkeypatch)
    second = _invoke(linked, monkeypatch)
    assert first.exit_code == second.exit_code == 0, (first.output, second.output)
    left, right = json.loads(first.output), json.loads(second.output)
    assert left["repository_key"] == right["repository_key"]
    assert left["source"] == right["source"] == str(ledger)
    assert left["watermark"] == right["watermark"]


def test_consumer_rechecks_binding_before_reading_history(context, monkeypatch):
    repo, linked, _ledger = context
    _activate_verified_environment(monkeypatch, _verified_environment(repo))
    result = CliRunner().invoke(app, ["comms", "status", str(linked)])
    assert result.exit_code != 0
    assert isinstance(result.exception, VerifiedContextError)
