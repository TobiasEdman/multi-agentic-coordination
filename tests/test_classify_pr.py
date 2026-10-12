"""Tests for .github/scripts/classify-pr.sh — risk-tier classifier.

Spec: docs/specs/tier2_multi_agent.md §C.1.

Each test builds a synthetic two-commit git repo, runs the classifier
against base..head, and asserts the (tier, lenses, models) output.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CLASSIFY = _REPO_ROOT / ".github" / "scripts" / "classify-pr.sh"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True
    ).strip()


def _init_repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "test@example.com")
    _git(r, "config", "user.name", "Test")
    (r / "seed.txt").write_text("seed\n")
    _git(r, "add", "seed.txt")
    _git(r, "commit", "-q", "-m", "seed")
    return r


def _classify(
    repo: Path, base: str = "HEAD~1", head: str = "HEAD", codex: str | None = None
) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "CODEX_REVIEW_ENABLED"}
    if codex is not None:
        env["CODEX_REVIEW_ENABLED"] = codex
    out = subprocess.check_output(
        ["bash", str(_CLASSIFY), base, head], cwd=repo, text=True, env=env
    )
    parsed: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            parsed[k] = v
    return parsed


# --- Tier boundaries --------------------------------------------------------


def test_trivial_one_file_few_lines(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "a.py").write_text("x = 1\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "tiny")
    out = _classify(repo)
    assert out["tier"] == "trivial"
    assert out["lenses"] == '["docs"]'
    assert out["models"] == '["claude"]'


def test_lite_medium_change(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    for i in range(3):
        (repo / f"m{i}.py").write_text("\n".join(f"line_{j}" for j in range(20)) + "\n")
        _git(repo, "add", f"m{i}.py")
    _git(repo, "commit", "-q", "-m", "lite")
    out = _classify(repo)
    assert out["tier"] == "lite"
    assert out["lenses"] == '["quality","docs"]'


def test_full_large_change(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    # 1 file, 200 LOC — exceeds lite's 100-LOC ceiling
    (repo / "big.py").write_text("\n".join(f"line_{j}" for j in range(200)) + "\n")
    _git(repo, "add", "big.py")
    _git(repo, "commit", "-q", "-m", "big")
    out = _classify(repo)
    assert out["tier"] == "full"
    assert out["lenses"] == '["quality","security","docs"]'


def test_full_many_files(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    # 25 files, 1 LOC each — exceeds lite's 20-file ceiling
    for i in range(25):
        (repo / f"f{i}.py").write_text("x\n")
        _git(repo, "add", f"f{i}.py")
    _git(repo, "commit", "-q", "-m", "many")
    out = _classify(repo)
    assert out["tier"] == "full"


# --- Security path override -------------------------------------------------


@pytest.mark.parametrize("dir_name", ["auth", "crypto", "secrets", "security"])
def test_security_paths_force_full(tmp_path: Path, dir_name: str) -> None:
    """A 1-line tweak under auth/ etc. is full-tier regardless of size."""
    repo = _init_repo(tmp_path)
    sec = repo / dir_name
    sec.mkdir()
    (sec / "tweak.py").write_text("x\n")
    _git(repo, "add", f"{dir_name}/tweak.py")
    _git(repo, "commit", "-q", "-m", "tiny security tweak")
    out = _classify(repo)
    assert out["tier"] == "full", f"{dir_name}/ should force full tier"
    assert out["lenses"] == '["quality","security","docs"]'


def test_security_substring_in_filename_is_not_full(tmp_path: Path) -> None:
    """`securitylog.py` (no /) must not trigger the security-path override."""
    repo = _init_repo(tmp_path)
    (repo / "securitylog.py").write_text("x\n")
    _git(repo, "add", "securitylog.py")
    _git(repo, "commit", "-q", "-m", "log helper")
    out = _classify(repo)
    assert out["tier"] == "trivial"


@pytest.mark.parametrize(
    "path",
    [
        ".agents/schema.json",
        ".agents/toolchain-lock.json",
        ".github/scripts/classify-pr.sh",
        ".github/workflows/ci.yml",
        "deploy/service.yml",
        "Dockerfile",
        "pyproject.toml",
        "requirements-ci.txt",
        "uv.lock",
        "scripts/provision_pilot_identity.py",
        "scripts/run_pilot_service.py",
        "scripts/run_pilot_worker.py",
        "scripts/sign_pilot_operator_authorization.py",
        "src/agentic_task/approval.py",
        "src/agentic_task/github_app.py",
        "src/agentic_task/github_integration.py",
        "src/agentic_task/goal_contract.py",
        "src/agentic_task/governance_client.py",
        "src/agentic_task/installer.py",
        "src/agentic_task/model_provider.py",
        "src/agentic_task/prewrite.py",
        "src/agentic_task/protected_paths.py",
        "src/agentic_task/reviewer_policy.py",
        "src/agentic_task/schema.py",
        "src/agentic_task/vendor_identity.py",
        "src/agentic_task/verified_context.py",
        "src/agentic_task/verified_toolchain.py",
        "src/agentic_task/worker.py",
        "src/agentic_task/resources/review-resources.json",
        "src/agentic_task/resources/toolchain-lock.json",
    ],
)
def test_governance_and_supply_chain_paths_force_full(
    tmp_path: Path, path: str
) -> None:
    """Tiny control-plane edits must always receive the security lens."""
    repo = _init_repo(tmp_path)
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x\n")
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", "tiny control-plane tweak")

    out = _classify(repo)

    assert out["tier"] == "full", f"{path} should force full tier"
    assert out["lenses"] == '["quality","security","docs"]'


# --- Output schema ----------------------------------------------------------


def test_outputs_contain_required_keys(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "a.py").write_text("x\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "x")
    out = _classify(repo)
    assert {"tier", "lenses", "models", "loc", "files"} <= out.keys()
    assert out["loc"].isdigit()
    assert out["files"].isdigit()


# --- Model routing ----------------------------------------------------------


@pytest.mark.parametrize("value,expected", [
    (None, '["claude"]'),
    ("true", '["claude","codex"]'),
    ("false", '["claude"]'),
    ("TRUE", '["claude"]'),
    ("", '["claude"]'),
])
def test_codex_joins_models_only_when_the_repository_opts_in(tmp_path, value, expected):
    repo = _init_repo(tmp_path)
    (repo / "a.py").write_text("x\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "x")
    assert _classify(repo, codex=value)["models"] == expected


# --- Consumer install --------------------------------------------------------


def test_copy_only_consumer_install_fails_closed_to_full_tier(tmp_path: Path) -> None:
    """Codex PR198 finding 4: a consumer copying only the documented files has
    no agentic_task.protected_paths; the classifier must still run, and must
    not under-classify."""
    import shutil

    repo = _init_repo(tmp_path)
    scripts = repo / ".github" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(_CLASSIFY, scripts / "classify-pr.sh")
    (repo / "a.py").write_text("x = 1\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "tiny")
    env = {k: v for k, v in os.environ.items() if k not in ("CODEX_REVIEW_ENABLED", "PYTHONPATH")}
    result = subprocess.run(
        ["bash", str(scripts / "classify-pr.sh"), "HEAD~1", "HEAD"],
        cwd=repo, text=True, capture_output=True, env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "tier=full" in result.stdout.splitlines()
    assert "Protected-path list unavailable" in result.stderr
