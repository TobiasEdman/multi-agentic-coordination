"""Tests for agentic_task.doctor — the task 0012 posture checks.

Each rule is exercised in both directions on throwaway git repos. The
module is offline and line-oriented by design; these tests pin the finding
codes so severities and semantics cannot drift silently.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentic_task.cli import app
from agentic_task.doctor import (
    _contains_placeholder_digest,
    _is_app_branch_update,
    check_branch_and_trailers,
    check_review_profile,
    check_toolchain_provenance,
    check_workflow_pinning,
    run_doctor,
)

runner = CliRunner()

PINNED = "11bd71901bbe5b1630ceea73d27597364c9af683"


def _git(repo: Path, *args: str, env: dict[str, str] | None = None,
         check: bool = True) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=check, env=env).stdout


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


# --- the Coordinator App's update-branch commit (task 0128) ----------------

BRANCH = "agent/te/claude/doctor-check"
BOT = ("multi-agentic-coordinator[bot]",
       "322525577+multi-agentic-coordinator[bot]@users.noreply.github.com")
GITHUB = ("GitHub", "noreply@github.com")
AGENT = ("claude-agent", "noreply@anthropic.com")
MISSING = [("error", "trailer-verified-by-missing"), ("error", "trailer-attribution-missing")]


def _rev(repo: Path, rev: str = "HEAD") -> str:
    return _git(repo, "rev-parse", rev).strip()


def _commit_on_main(repo: Path, name: str, text: str) -> str:
    _git(repo, "checkout", "-q", "main")
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"base: {name}")
    sha = _rev(repo)
    _git(repo, "checkout", "-q", BRANCH)
    return sha


def _behind_base(tmp_path: Path, base_file: str = "base.txt") -> tuple[Path, str, str]:
    """An agent branch with one compliant commit, behind a base that moved on."""
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", BRANCH)
    _agent_commit(repo, "feat: x" + GOOD_TRAILERS)
    head = _rev(repo)
    return repo, head, _commit_on_main(repo, base_file, "the base moved on\n")


def _merge(repo: Path, parents: list[str], *, author: tuple[str, str] = BOT,
           committer: tuple[str, str] = GITHUB, message: str | None = None,
           tree: str | None = None, sign: bool = False) -> str:
    """Write a merge as GitHub's update-branch records it; move the branch to it."""
    if tree is None:  # what merging the parents gives, conflict markers included
        tree = _git(repo, "merge-tree", "--write-tree", *parents, check=False).split("\n")[0]
    env = {**os.environ, "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
           "GIT_COMMITTER_NAME": committer[0], "GIT_COMMITTER_EMAIL": committer[1]}
    args = ["commit-tree", *(["-S"] if sign else []), tree,
            "-m", message or f"Merge branch 'main' into {BRANCH}"]
    for parent in parents:
        args += ["-p", parent]
    sha = _git(repo, *args, env=env).strip()
    _git(repo, "reset", "-q", "--hard", sha)
    return sha


def test_app_update_branch_commit_needs_no_trailers(tmp_path: Path) -> None:
    repo, head, base = _behind_base(tmp_path)
    _merge(repo, [head, base])
    assert check_branch_and_trailers(repo) == []


def test_update_under_another_bot_user_id_needs_no_trailers(tmp_path: Path) -> None:
    # update-branch reads the bot's id live; offline doctor checks the login.
    repo, head, base = _behind_base(tmp_path)
    _merge(repo, [head, base],
           author=(BOT[0], "1+multi-agentic-coordinator[bot]@users.noreply.github.com"))
    assert check_branch_and_trailers(repo) == []


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="signing needs ssh-keygen")
def test_signed_update_needs_no_trailers_under_log_show_signature(tmp_path: Path) -> None:
    repo, head, base = _behind_base(tmp_path)
    key = tmp_path / "signing-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                   capture_output=True, check=True)
    for name, value in (("gpg.format", "ssh"), ("user.signingKey", str(key)),
                        ("log.showSignature", "true")):
        _git(repo, "config", name, value)
    sha = _merge(repo, [head, base], sign=True)
    # The hostile state: a plain formatted read no longer starts with the parents.
    assert _git(repo, "log", "-1", "--format=%P", sha).split("\n")[0] != f"{head} {base}"
    assert check_branch_and_trailers(repo) == []


def test_agent_authored_merge_without_trailers_is_error(tmp_path: Path) -> None:
    repo, head, base = _behind_base(tmp_path)
    sha = _merge(repo, [head, base], author=AGENT)
    findings = check_branch_and_trailers(repo)
    assert _codes(findings) == MISSING
    assert all(f.message.startswith(sha[:9]) for f in findings)


@pytest.mark.parametrize("merge", [False, True], ids=["commit", "merge"])
def test_bot_named_only_in_the_message_is_error(tmp_path: Path, merge: bool) -> None:
    repo, head, base = _behind_base(tmp_path)
    claim = (f"Merge branch 'main' into {BRANCH}\n\nAuthor: {BOT[0]} <{BOT[1]}>\n"
             f"Committer: {GITHUB[0]} <{GITHUB[1]}>")
    if merge:
        _merge(repo, [head, base], author=AGENT, committer=AGENT, message=claim)
    else:
        _agent_commit(repo, claim)
    assert _codes(check_branch_and_trailers(repo)) == MISSING


# Bot-authored commits that are not the update; each id names what differs.
NOT_AN_UPDATE = {
    "committed-by-the-bot": lambda repo, head, base: {"parents": [head, base], "committer": BOT},
    "another-bot": lambda repo, head, base: {"parents": [head, base], "author": (
        "other-app[bot]", "322525577+other-app[bot]@users.noreply.github.com")},
    "bot-name-agent-address": lambda repo, head, base: {
        "parents": [head, base], "author": (BOT[0], AGENT[1])},
    "one-parent-on-the-branch": lambda repo, head, base: {
        "parents": [head], "tree": _rev(repo, f"{base}^{{tree}}")},
    "one-parent-on-the-base": lambda repo, head, base: {
        "parents": [base], "tree": _rev(repo, f"{base}^{{tree}}")},
    # The App's landing-commit shape: the predicate refuses the order.
    "base-then-head": lambda repo, head, base: {"parents": [base, head]},
    "no-parent-on-the-branch": lambda repo, head, base: {
        "parents": [base, _rev(repo, "main~1")]},
    "no-parent-on-the-base": lambda repo, head, base: {"parents": [head, _side(repo)]},
    "changes-of-its-own": lambda repo, head, base: {
        "parents": [head, base], "tree": _rev(repo, f"{head}^{{tree}}")},
}


def _side(repo: Path) -> str:
    """A compliant commit that is not on the base."""
    _git(repo, "checkout", "-q", "--detach", "main~1")
    (repo / "side.txt").write_text("unlanded\n")
    _git(repo, "add", "side.txt")
    _git(repo, "commit", "-q", "-m", "side" + GOOD_TRAILERS)
    sha = _rev(repo)
    _git(repo, "checkout", "-q", BRANCH)
    return sha


@pytest.mark.parametrize("case", sorted(NOT_AN_UPDATE))
def test_bot_authored_commit_that_is_not_the_update_is_error(tmp_path: Path, case: str) -> None:
    repo, head, base = _behind_base(tmp_path)
    sha = _merge(repo, **NOT_AN_UPDATE[case](repo, head, base))
    findings = check_branch_and_trailers(repo)
    assert _codes(findings) == MISSING
    assert all(f.message.startswith(sha[:9]) for f in findings)


def test_unreadable_commit_is_not_the_update(tmp_path: Path) -> None:
    assert _is_app_branch_update(_repo(tmp_path), "0" * 40, set()) is False


def test_bot_authored_conflicted_merge_is_error(tmp_path: Path) -> None:
    repo, head, base = _behind_base(tmp_path, base_file="work.txt")
    assert "CONFLICT" in _git(repo, "merge-tree", "--write-tree", head, base, check=False)
    _merge(repo, [head, base])
    assert _codes(check_branch_and_trailers(repo)) == MISSING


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
