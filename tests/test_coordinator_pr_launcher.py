from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tomllib

import pytest

from agentic_task import coordinator_pr, verified_toolchain as toolchain
from tests import test_coordinator_pr as pr_fixtures

KEY = pr_fixtures.KEY
pr_context = pr_fixtures.context


def launcher_args(pr_context, *, profile="operator", forwarded=None):
    roots = pr_context["roots"]
    return ["--repo", str(pr_context["repo"]), "--operator-prefix", roots[1],
            "--runtime-root", roots[2], "--trust-root", roots[3],
            "--release-lock", str(Path(roots[3]) / "toolchain-lock.json"),
            "--git", "/usr/bin/git", "--wheel", "/fixture.whl", "--install-profile", profile,
            "--author-name", "Codex", "--author-email", "noreply@openai.com",
            "agentic-coordinator-pr", "--", *(pr_context["args"] if forwarded is None else forwarded)]


@pytest.mark.parametrize("operation", ["create", "observe"])
def test_launcher_constructs_operator_context_after_verification(pr_context, monkeypatch, capsys, operation):
    environment = pr_context["environment"].copy()
    environment.pop("AGENTIC_VERIFIED_PR_ROOTS")
    calls = []

    def verify(*_args, **kwargs):
        calls.append(("verify", kwargs))
        assert kwargs["install_profile"] == "operator"
        return {"fixture": True}, environment.copy()

    def child(argv, **kwargs):
        calls.append(("child", argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b'{"publication":"observed"}\n', b"")

    monkeypatch.setattr(toolchain, "verify", verify)
    monkeypatch.setattr(toolchain, "_run_bounded", child)
    forwarded = pr_context["args"].copy()
    forwarded[0] = operation
    if operation == "observe":
        forwarded += ["--pr-number", "41"]
    assert toolchain.main(launcher_args(pr_context, forwarded=forwarded)) == 0
    assert [call[0] for call in calls] == ["verify", "child"]
    _, argv, kwargs = calls[1]
    assert "agentic_task.coordinator_pr" in argv
    assert all(flag in argv for flag in ("-I", "-S", "-B"))
    assert argv[-len(forwarded):] == forwarded
    child_environment = kwargs["environment"]
    assert json.loads(child_environment["AGENTIC_VERIFIED_PR_ROOTS"]) == pr_context["roots"]
    assert "AGENTIC_VERIFIED_COMMENT_ROOTS" not in child_environment
    assert KEY.decode() not in str(calls) + capsys.readouterr().out


@pytest.mark.parametrize("profile", ["coordination", "service", "worker"])
def test_other_profiles_refuse_before_verification_or_child(pr_context, monkeypatch, profile):
    def forbidden(*_args, **_kwargs):
        pytest.fail("wrong profile reached verification or child execution")

    monkeypatch.setattr(toolchain, "verify", forbidden)
    monkeypatch.setattr(toolchain, "_run_bounded", forbidden)
    assert toolchain.main(launcher_args(pr_context, profile=profile)) == 1


@pytest.mark.parametrize("change", [
    "duplicate", "unknown", "abbreviation", "equals", "missing", "positional",
    "mixed-help-first", "mixed-help-last", "relative", "wrong-repo", "bad-hash",
    "observe-without-number", "create-with-number", "bad-number", "wrong-operation",
])
def test_invalid_commands_stop_before_verification_and_child(pr_context, monkeypatch, change):
    args = pr_context["args"].copy()
    if change == "duplicate":
        args[args.index("--body-file")] = "--key-file"
    elif change == "unknown":
        args[args.index("--body-file")] = "--token"
    elif change == "abbreviation":
        args[args.index("--intent-file")] = "--intent"
    elif change == "equals":
        index = args.index("--repo")
        args[index:index + 2] = ["--repo=" + args[index + 1]]
    elif change == "missing":
        args.pop()
    elif change == "positional":
        args += ["extra"]
    elif change == "mixed-help-first":
        args = ["--help", *args]
    elif change == "mixed-help-last":
        args += ["--help"]
    elif change == "relative":
        args[args.index("--body-file") + 1] = "body.md"
    elif change == "wrong-repo":
        args[args.index("--repo") + 1] = "/other"
    elif change == "bad-hash":
        args[args.index("--intent-sha256") + 1] = "A" * 64
    elif change == "observe-without-number":
        args[0] = "observe"
    elif change == "create-with-number":
        args += ["--pr-number", "41"]
    elif change == "bad-number":
        args[0] = "observe"
        args += ["--pr-number", "0"]
    else:
        args[0] = "publish"

    def forbidden(*_args, **_kwargs):
        pytest.fail("invalid grammar reached verification or child execution")

    monkeypatch.setattr(toolchain, "verify", forbidden)
    monkeypatch.setattr(toolchain, "_run_bounded", forbidden)
    assert toolchain.main(launcher_args(pr_context, forwarded=args)) == 1


@pytest.mark.parametrize("option", ["-h", "--help"])
def test_help_has_no_publisher_authentication(pr_context, monkeypatch, option):
    def forbidden(*_args, **_kwargs):
        pytest.fail("help reached credentials or transport")

    monkeypatch.setattr(coordinator_pr, "_inputs", forbidden)
    monkeypatch.setattr(coordinator_pr, "OperatorPRTransport", forbidden)
    assert toolchain._require_bound_repo("agentic-coordinator-pr", [option], pr_context["repo"]) is False
    assert coordinator_pr.main([option]) == 0


def test_ambient_authority_and_import_paths_are_not_forwarded(pr_context, monkeypatch):
    for name in ("AGENTIC_VERIFIED_PR_ROOTS", "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE",
                 "AGENTIC_GITHUB_APP_ID", "GH_TOKEN", "GITHUB_TOKEN", "PYTHONPATH",
                 "PYTHONHOME", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "attacker-value")
    environment = toolchain._trusted_environment(
        pr_context["repo"], Path("/usr/bin/git"), "Codex", "noreply@openai.com")
    assert "AGENTIC_VERIFIED_PR_ROOTS" not in environment
    assert "attacker-value" not in environment.values()


def test_packaged_operator_inventory_is_exact_on_both_platforms():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())
    name = "agentic-coordinator-pr"
    assert project["project"]["scripts"][name] == "agentic_task.coordinator_pr:main"
    assert toolchain._EXPECTED_CONSOLE_SCRIPTS[name] == "agentic_task.coordinator_pr:main"
    assert toolchain._LAUNCHER_TOOL_PROFILES[name] == "operator"
    assert toolchain._LAUNCHER_MODULES[name] == "agentic_task.coordinator_pr"
    lock = toolchain._load_lock((root / "src/agentic_task/resources/toolchain-lock.json").read_bytes())
    assert set(lock["runtime_profiles"]) == {"Darwin-arm64-cpython-314", "Linux-aarch64-cpython-312"}
    for platform in lock["runtime_profiles"].values():
        for profile, record in platform["install_profiles"].items():
            assert (name in record["entrypoints"]) == (profile == "operator")
