"""Tests for agentic_task.doctor — the task 0012 posture checks.

Each rule is exercised in both directions on throwaway git repos. The
module is offline and line-oriented by design; these tests pin the finding
codes so severities and semantics cannot drift silently.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from agentic_task.cli import app
from agentic_task.doctor import (
    _contains_placeholder_digest,
    check_branch_and_trailers,
    check_review_profile,
    check_toolchain_provenance,
    check_workflow_pinning,
    run_doctor,
)

runner = CliRunner()

PINNED = "11bd71901bbe5b1630ceea73d27597364c9af683"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def _repo(tmp_path: Path, name: str = "demo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("demo\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _workflow(repo: Path, name: str, text: str) -> None:
    directory = repo / ".github" / "workflows"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(text)


def _codes(findings: list) -> list[tuple[str, str]]:
    return [(f.severity, f.code) for f in findings]


# --- workflow pinning -------------------------------------------------------


def test_floating_action_without_id_token_is_warning(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _workflow(repo, "ci.yml", "jobs:\n  t:\n    steps:\n      - uses: actions/checkout@v4\n")
    assert _codes(check_workflow_pinning(repo)) == [("warning", "workflow-action-floating")]


def test_floating_action_with_id_token_is_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _workflow(
        repo,
        "review.yml",
        "permissions:\n  id-token: write\njobs:\n  r:\n    steps:\n"
        "      - uses: anthropics/claude-code-action@v1\n",
    )
    assert _codes(check_workflow_pinning(repo)) == [("error", "workflow-action-floating")]


def test_pinned_and_local_actions_are_clean(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _workflow(
        repo,
        "ci.yml",
        f"jobs:\n  t:\n    steps:\n      - uses: actions/checkout@{PINNED}\n"
        "      - uses: ./local/action\n",
    )
    assert check_workflow_pinning(repo) == []


# --- review profile ---------------------------------------------------------


def _review_workflow(repo: Path, *, id_token: bool) -> None:
    grant = "permissions:\n  id-token: write\n" if id_token else "permissions:\n  contents: read\n"
    _workflow(repo, "agent-review.yml", grant + "jobs: {}\n")


def _marker(repo: Path, profile: object) -> None:
    directory = repo / ".agents"
    directory.mkdir(exist_ok=True)
    (directory / "review-profile.json").write_text(json.dumps({"profile": profile}))


def test_review_workflow_without_marker_warns_undeclared(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _review_workflow(repo, id_token=False)
    assert _codes(check_review_profile(repo)) == [("warning", "review-profile-undeclared")]


def test_advisory_profile_with_id_token_is_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _review_workflow(repo, id_token=True)
    _marker(repo, "advisory")
    assert _codes(check_review_profile(repo)) == [("error", "review-profile-violated")]


def test_functioning_profile_without_id_token_is_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _review_workflow(repo, id_token=False)
    _marker(repo, "functioning")
    assert _codes(check_review_profile(repo)) == [("error", "review-profile-violated")]


def test_matching_profiles_are_clean(tmp_path: Path) -> None:
    advisory = _repo(tmp_path, "advisory")
    _review_workflow(advisory, id_token=False)
    _marker(advisory, "advisory")
    functioning = _repo(tmp_path, "functioning")
    _review_workflow(functioning, id_token=True)
    _marker(functioning, "functioning")
    assert check_review_profile(advisory) == []
    assert check_review_profile(functioning) == []


def test_invalid_marker_is_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _marker(repo, "supervised")
    assert _codes(check_review_profile(repo)) == [("error", "review-profile-invalid")]


# --- toolchain provenance ---------------------------------------------------


def _manifest(repo: Path) -> None:
    directory = repo / ".agents"
    directory.mkdir(exist_ok=True)
    (directory / "install-manifest.json").write_text('{"installer_version": "4"}')


def test_placeholder_lock_digests_warn(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _manifest(repo)
    (repo / ".agents" / "toolchain-lock.json").write_text(
        json.dumps(
            {
                "package": {
                    "reviewed_source": {"commit": "0" * 40},
                    "wheel": {"sha256": "0" * 64},
                }
            }
        )
    )
    assert _codes(check_toolchain_provenance(repo)) == [("warning", "toolchain-lock-placeholder")]


def test_real_lock_digests_are_clean(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _manifest(repo)
    (repo / ".agents" / "toolchain-lock.json").write_text(
        json.dumps(
            {
                "package": {
                    "reviewed_source": {"commit": "58fae794" + "a" * 32},
                    "wheel": {"sha256": "c917b40e" + "b" * 56},
                }
            }
        )
    )
    assert check_toolchain_provenance(repo) == []


def test_nested_profile_placeholder_warns(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _manifest(repo)
    (repo / ".agents" / "toolchain-lock.json").write_text(
        json.dumps(
            {
                "package": {
                    "reviewed_source": {"commit": "58fae794" + "a" * 32},
                    "wheel": {"sha256": "c917b40e" + "b" * 56},
                },
                "runtime_profiles": {
                    "Darwin-arm64-cpython-314": {"tools": {"docker": {"sha256": "0" * 64}}}
                },
            }
        )
    )
    assert _codes(check_toolchain_provenance(repo)) == [("warning", "toolchain-lock-placeholder")]


def test_non_object_lock_is_unreadable(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _manifest(repo)
    (repo / ".agents" / "toolchain-lock.json").write_text("[]")
    assert _codes(check_toolchain_provenance(repo)) == [("error", "toolchain-lock-unreadable")]


def test_deep_lock_is_reported_as_unreadable(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _manifest(repo)
    nested = "{}"
    for _ in range(1100):
        nested = '{"child":' + nested + "}"
    (repo / ".agents" / "toolchain-lock.json").write_text(nested)

    assert _codes(check_toolchain_provenance(repo)) == [("error", "toolchain-lock-unreadable")]


def test_iterative_placeholder_scan_handles_deep_values() -> None:
    value: object = "0" * 64
    for _ in range(2000):
        value = {"child": value}

    assert _contains_placeholder_digest(value)


def test_manifest_without_lock_points_to_verified_repair(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _manifest(repo)
    findings = check_toolchain_provenance(repo)
    assert _codes(findings) == [("warning", "toolchain-lock-missing")]
    assert "exact verified init --apply" in findings[0].message
    assert "task 0011" not in findings[0].message


def test_toolchain_lock_symlink_is_unreadable(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _manifest(repo)
    target = tmp_path / "outside.json"
    target.write_text("{}\n")
    (repo / ".agents" / "toolchain-lock.json").symlink_to(target)

    assert _codes(check_toolchain_provenance(repo)) == [("error", "toolchain-lock-unreadable")]


def test_toolchain_lock_fifo_is_rejected_without_blocking(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _manifest(repo)
    os.mkfifo(repo / ".agents" / "toolchain-lock.json")

    assert _codes(check_toolchain_provenance(repo)) == [("error", "toolchain-lock-unreadable")]


def test_oversized_toolchain_lock_is_unreadable(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _manifest(repo)
    (repo / ".agents" / "toolchain-lock.json").write_bytes(b" " * (1024 * 1024 + 1))

    assert _codes(check_toolchain_provenance(repo)) == [("error", "toolchain-lock-unreadable")]


# --- branch naming + trailers ----------------------------------------------


def _agent_commit(repo: Path, message: str) -> None:
    path = repo / "work.txt"
    path.write_text(message)
    _git(repo, "add", "work.txt")
    _git(repo, "commit", "-q", "-m", message)


GOOD_TRAILERS = (
    "\n\nVerified-by: pytest — passed\nCo-Authored-By: Claude Fable 5 <noreply@anthropic.com>"
)


def test_non_agent_branch_is_skipped(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert check_branch_and_trailers(repo) == []


def test_malformed_agent_branch_name_is_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "agent/te/fable/thing")
    _agent_commit(repo, "feat: x" + GOOD_TRAILERS)
    codes = _codes(check_branch_and_trailers(repo))
    assert ("error", "branch-naming") in codes


def test_compliant_agent_branch_is_clean(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "agent/te/claude/doctor-check")
    _agent_commit(repo, "feat: x" + GOOD_TRAILERS)
    assert check_branch_and_trailers(repo) == []


def test_missing_trailers_are_errors(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "agent/te/claude/doctor-check")
    _agent_commit(repo, "feat: no trailers at all")
    codes = _codes(check_branch_and_trailers(repo))
    assert ("error", "trailer-verified-by-missing") in codes
    assert ("error", "trailer-attribution-missing") in codes


def test_cross_vendor_attribution_is_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "agent/te/codex/doctor-check")
    _agent_commit(
        repo,
        "feat: x\n\nVerified-by: smoke\nCo-Authored-By: Codex Fable 5 <noreply@anthropic.com>",
    )
    codes = _codes(check_branch_and_trailers(repo))
    assert ("error", "trailer-vendor-mismatch") in codes


# --- CLI --------------------------------------------------------------------


def test_cli_doctor_json_and_exit_codes(tmp_path: Path) -> None:
    clean = _repo(tmp_path, "clean")
    result = runner.invoke(app, ["doctor", str(clean), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []

    dirty = _repo(tmp_path, "dirty")
    _review_workflow(dirty, id_token=True)
    _marker(dirty, "advisory")
    result = runner.invoke(app, ["doctor", str(dirty)])
    assert result.exit_code == 1
    assert "review-profile-violated" in result.output


def test_run_doctor_aggregates_all_checks(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _workflow(repo, "ci.yml", "jobs:\n  t:\n    steps:\n      - uses: actions/checkout@v4\n")
    _manifest(repo)
    codes = {code for _, code in _codes(run_doctor(repo))}
    assert codes == {"workflow-action-floating", "toolchain-lock-missing"}
