"""Pre-import grammar and operator dispatch; packaged execution is tested separately."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

import pytest

from agentic_task import verified_toolchain as launcher
from agentic_task import review_workflow as workflow
from tests.test_installed_review_resources import _repository, _verified_environment
from tests.test_review_workflow import argument_list


TOOL = "agentic-review-workflow"
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("operation", ("prepare", "publish", "integrate", "observe"))
def test_one_closed_grammar_is_used_before_import_and_in_child(operation):
    arguments = argument_list(operation)
    assert launcher._review_workflow_arguments(arguments) == workflow.parse_arguments(arguments)
    assert launcher._require_bound_repo(TOOL, arguments, Path("/fixture/repo")) is False
    with pytest.raises(launcher.VerificationError, match="repository differs"):
        launcher._require_bound_repo(TOOL, arguments, Path("/another/repo"))


@pytest.mark.parametrize("arguments", ([], ["-h"], ["--help", "prepare"], ["prepare", "--help"],
                                         ["integrate", "--human-approval"], ["author"], ["verdict"]))
def test_only_standalone_long_help_or_closed_operations_are_admitted(arguments):
    with pytest.raises(launcher.VerificationError):
        launcher._require_bound_repo(TOOL, arguments, Path("/fixture/repo"))
    assert launcher._require_bound_repo(TOOL, ["--help"], Path("/fixture/repo")) is False


@pytest.mark.parametrize("profile", ("coordination", "service", "worker"))
def test_other_profiles_cannot_dispatch_the_workflow(profile):
    with pytest.raises(launcher.VerificationError, match="requires the operator"):
        launcher._require_tool_install_profile(TOOL, profile)
    launcher._require_tool_install_profile(TOOL, "operator")


def test_entrypoint_and_both_embedded_operator_inventories_agree():
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert metadata["project"]["scripts"][TOOL] == "agentic_task.review_workflow:main"
    lock = launcher._load_lock((ROOT / "src/agentic_task/resources/toolchain-lock.json").read_bytes())
    assert len(lock["runtime_profiles"]) == 2
    for profile in lock["runtime_profiles"].values():
        for name, install in profile["install_profiles"].items():
            assert install["entrypoints"].count(TOOL) == (1 if name == "operator" else 0)
    assert launcher._LAUNCHER_MODULES[TOOL] == "agentic_task.review_workflow"


def test_closed_grammar_does_not_import_the_operational_package(tmp_path):
    script = tmp_path / "preimport.py"
    script.write_text("""import importlib.util, sys
spec = importlib.util.spec_from_file_location('standalone_launcher', sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module._review_workflow_arguments(sys.argv[2:])
assert not any(name == 'agentic_task' or name.startswith('agentic_task.') for name in sys.modules)
print('stdlib-only grammar')
""")
    result = subprocess.run([sys.executable, "-I", "-S", "-B", str(script), str(Path(launcher.__file__)),
                             *argument_list("observe")], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "stdlib-only grammar"


def test_ambient_credentials_and_workflow_context_are_not_forwarded(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    for name in ("AGENTIC_VERIFIED_WORKFLOW_ROOTS", "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE",
                 "AGENTIC_GITHUB_APP_ID", "GH_TOKEN", "GITHUB_TOKEN", "PYTHONPATH",
                 "HTTPS_PROXY", "SSL_CERT_FILE"):
        monkeypatch.setenv(name, "synthetic-ambient-secret")
    environment = launcher._trusted_environment(repo, Path("/usr/bin/git"), "Test", "test@example.invalid")
    assert "AGENTIC_VERIFIED_WORKFLOW_ROOTS" not in environment
    assert "synthetic-ambient-secret" not in json.dumps(environment)


@pytest.mark.parametrize("operation", ("prepare", "publish", "integrate", "observe"))
def test_dispatch_binds_exact_six_roots_and_isolated_module(tmp_path, monkeypatch, capsys, operation):
    repo = _repository(tmp_path / "repo")
    environment = _verified_environment(repo)
    roots = [environment[name] for name in workflow._ROOT_NAMES]
    # Unit scope: physical artifact verification is supplied by the existing
    # environment fixture here; the separate packaged test keeps it real.
    monkeypatch.setattr(launcher, "verify", lambda *_a, **_k: ({"fixture": True}, environment.copy()))
    calls = []

    def child(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b'{"success":true}\n', b"")

    monkeypatch.setattr(launcher, "_run_bounded", child)
    arguments = argument_list(operation)
    arguments[arguments.index("--repo") + 1] = str(repo)
    options = ["--repo", str(repo), "--operator-prefix", roots[1], "--runtime-root", roots[2],
               "--trust-root", roots[3], "--release-lock", str(Path(roots[3]) / "toolchain-lock.json"),
               "--git", "/usr/bin/git", "--wheel", "/fixture.whl", "--install-profile", "operator",
               "--author-name", "Test", "--author-email", "test@example.invalid"]
    assert launcher.main([*options, TOOL, "--", *arguments]) == 0
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert "agentic_task.review_workflow" in argv
    assert kwargs["timeout"] == 600
    assert all(flag in argv for flag in ("-I", "-S", "-B"))
    assert json.loads(kwargs["environment"]["AGENTIC_VERIFIED_WORKFLOW_ROOTS"]) == roots
    assert "gh" not in argv and "agentic_task.cli" not in argv
    assert '"success":true' in capsys.readouterr().out


def test_direct_module_invocation_refuses_before_credential_access():
    environment = {name: value for name, value in os.environ.items()
                   if not name.startswith(("AGENTIC_", "GH_", "GITHUB_"))}
    # Source module execution is a negative fixture, never an operational path.
    result = subprocess.run([sys.executable, "-B", "-m", "agentic_task.review_workflow",
                             *argument_list("integrate")], env=environment,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 1
    value = json.loads(result.stdout)
    assert value == {"success": False, "effect": "refused", "error_code": "verified-operator-required"}
    assert result.stderr == ""


HUMAN_REF = "https://github.com/fixture/repository/pull/7#issuecomment-10"
HUMAN_OPTION_FORMS = {
    "added": ["--human-approval", HUMAN_REF],
    "repeated": ["--human-approval", HUMAN_REF, "--human-approval", HUMAN_REF],
    "joined": ["--human-approval=" + HUMAN_REF],
    "bare": ["--human-approval"],
    "dash-value": ["--human-approval", "-"],
    "short": ["-H", HUMAN_REF],
    "reviewer-human": ["--reviewer", "human"],
}


@pytest.mark.parametrize("form", sorted(HUMAN_OPTION_FORMS))
def test_human_approval_is_never_a_launcher_option(form):
    """Task 0095: the approval rides only in the digest-bound request file."""
    arguments = argument_list("integrate") + HUMAN_OPTION_FORMS[form]
    with pytest.raises(launcher.VerificationError, match="invalid-options"):
        launcher._review_workflow_arguments(arguments)
    with pytest.raises(workflow.WorkflowError, match="invalid-options"):
        workflow.parse_arguments(arguments)
    position = arguments.index("--receipt")
    inserted = arguments[:position] + HUMAN_OPTION_FORMS[form] + arguments[position:]
    with pytest.raises(launcher.VerificationError, match="invalid-options"):
        launcher._review_workflow_arguments(inserted)


@pytest.mark.parametrize("form", sorted(HUMAN_OPTION_FORMS))
def test_human_approval_option_refuses_before_verification_or_dispatch(tmp_path, monkeypatch, capsys, form):
    repo = _repository(tmp_path / "repo")
    environment = _verified_environment(repo)
    roots = [environment[name] for name in workflow._ROOT_NAMES]
    touched = []
    monkeypatch.setattr(launcher, "verify", lambda *_a, **_k: touched.append("verify"))
    monkeypatch.setattr(launcher, "_run_bounded", lambda *_a, **_k: touched.append("child"))
    arguments = argument_list("integrate")
    arguments[arguments.index("--repo") + 1] = str(repo)
    options = ["--repo", str(repo), "--operator-prefix", roots[1], "--runtime-root", roots[2],
               "--trust-root", roots[3], "--release-lock", str(Path(roots[3]) / "toolchain-lock.json"),
               "--git", "/usr/bin/git", "--wheel", "/fixture.whl", "--install-profile", "operator",
               "--author-name", "Test", "--author-email", "test@example.invalid"]
    assert launcher.main([*options, TOOL, "--", *arguments, *HUMAN_OPTION_FORMS[form]]) != 0
    assert touched == []
    captured = capsys.readouterr()
    assert "invalid-options" in captured.err and not captured.out
