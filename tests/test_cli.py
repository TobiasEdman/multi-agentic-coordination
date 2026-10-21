"""End-to-end tests for the agentic-task CLI subcommands.

Each test gets a fresh tmp git repo (no remote) via the ``repo`` fixture.
Local-only claim/complete operations compare-and-swap a common-directory ref;
remote tests use a temporary bare repository as the canonical authority.

Source spec: docs/specs/tier2_multi_agent.md §A.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agentic_task import cli
from agentic_task.cli import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _agent_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation commands require AGENT_MODEL naming the exact model.

    "Test Model 1" carries no known vendor family token, so it is valid under
    every runtime; tests exercising model validation override it explicitly.
    """
    monkeypatch.setenv("AGENT_MODEL", "Test Model 1")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Initialise a tmp git repo with .agents/tasks/ scaffold."""
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    for k, v in [
        ("user.email", "t@t.t"),
        ("user.name", "t"),
        ("commit.gpgsign", "false"),
    ]:
        subprocess.run(["git", "-C", str(tmp_path), "config", k, v], check=True)
    (tmp_path / ".agents" / "tasks").mkdir(parents=True)
    # Initial commit provides a stable baseline for mutation assertions.
    (tmp_path / ".agents" / "tasks" / ".gitkeep").write_text("")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "init"], check=True)
    return tmp_path


def _add_pending(repo: Path, task_id: str, **overrides: Any) -> None:
    task: dict[str, Any] = {
        "id": task_id,
        "subject": f"task {task_id}",
        "status": "pending",
        "claimed_by": None,
        "runtime": None,
        "claimed_at": None,
        "completed_at": None,
        "created_at": "2026-04-27T13:00:00Z",
        "updated_at": "2026-04-27T13:00:00Z",
    }
    task.update(overrides)
    f = repo / ".agents" / "tasks" / f"{task_id}.json"
    f.write_text(json.dumps(task, indent=2) + "\n")
    subprocess.run(["git", "-C", str(repo), "add", str(f)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", f"task {task_id}: pending"],
        check=True,
    )


def _read_task(repo: Path, task_id: str) -> dict[str, Any]:
    return json.loads((repo / ".agents" / "tasks" / f"{task_id}.json").read_text())


def _git_log(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "log", "--oneline"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _set_identity(
    monkeypatch: pytest.MonkeyPatch,
    agent_id: str = "te-codex",
    runtime: str = "codex",
) -> None:
    monkeypatch.setenv("AGENT_ID", agent_id)
    monkeypatch.setenv("AGENT_RUNTIME", runtime)


def _latest_commit_format(repo: Path, format_string: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "log", "-1", f"--format={format_string}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _parsed_trailers(repo: Path) -> str:
    message = _latest_commit_format(repo, "%B")
    return subprocess.run(
        ["git", "interpret-trailers", "--parse"],
        input=message,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _remote_claim_sha(repo: Path, task_id: str) -> str:
    output = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "ls-remote",
            "--heads",
            "origin",
            f"refs/heads/agentic-task/claims/{task_id}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return output.split()[0] if output else ""


# --- claim ------------------------------------------------------------------


def test_claim_picks_lowest_id_pending(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_pending(repo, "0002")
    _add_pending(repo, "0001")  # added later, but lowest id wins
    monkeypatch.setenv("AGENT_ID", "te-claude")
    monkeypatch.setenv("AGENT_RUNTIME", "claude")

    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 0, result.output
    assert "0001" in result.output

    task = _read_task(repo, "0001")
    assert task["status"] == "claimed"
    assert task["claimed_by"] == "te-claude"
    assert task["runtime"] == "claude"
    assert task["claimed_at"].endswith("Z")
    # 0002 untouched
    assert _read_task(repo, "0002")["status"] == "pending"
    # commit landed
    assert "claimed by te-claude" in _git_log(repo)
    trailers = _parsed_trailers(repo)
    assert "Verified-by: agentic-task claim — task schema validated" in trailers
    assert "Co-Authored-By: Test Model 1 <noreply@anthropic.com>" in trailers


@pytest.mark.parametrize("selection", [[], ["--task-id", "0002"]])
def test_claim_warns_when_goal_scope_overlaps_active_claim(
    repo: Path, monkeypatch: pytest.MonkeyPatch, selection: list[str]
) -> None:
    from agentic_task.goal_contract import goal_digest

    def goal(scope: list[str]) -> dict[str, Any]:
        return {
            "schema_version": "1",
            "objective": "touch shared files",
            "scope": scope,
            "acceptance_criteria": ["tests pass"],
            "non_goals": [],
            "constraints": [],
        }

    active_goal = goal(["src/shared/**"])
    _add_pending(
        repo,
        "0001",
        status="claimed",
        claimed_by="te-codex",
        runtime="codex",
        claimed_at="2026-04-27T13:01:00Z",
        goal=active_goal,
        goal_sha256=goal_digest(active_goal),
    )
    pending_goal = goal(["src/shared/module.py"])
    _add_pending(
        repo, "0002", goal=pending_goal, goal_sha256=goal_digest(pending_goal)
    )
    _set_identity(monkeypatch, agent_id="te-claude", runtime="claude")

    result = runner.invoke(app, ["claim", str(repo), *selection])

    assert result.exit_code == 0, result.output
    assert "may overlap active task 0001" in result.output
    assert "te-codex" in result.output
    assert _read_task(repo, "0002")["status"] == "claimed"


def test_claim_requires_agent_id(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_pending(repo, "0001")
    monkeypatch.delenv("AGENT_ID", raising=False)
    monkeypatch.setenv("AGENT_RUNTIME", "claude")
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 2
    assert "AGENT_ID" in result.output


@pytest.mark.parametrize("agent_id", ["line\nbreak", "space id", "a" * 65])
def test_claim_rejects_unsafe_agent_identity_before_mutation(
    repo: Path, monkeypatch: pytest.MonkeyPatch, agent_id: str
) -> None:
    _add_pending(repo, "0001")
    before = _head_sha(repo)
    _set_identity(monkeypatch, agent_id)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 2
    assert _head_sha(repo) == before
    assert _read_task(repo, "0001")["status"] == "pending"


def test_claim_requires_valid_runtime(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_pending(repo, "0001")
    monkeypatch.setenv("AGENT_ID", "te-claude")
    monkeypatch.setenv("AGENT_RUNTIME", "bard")
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 2
    assert "AGENT_RUNTIME" in result.output


def test_claim_no_pending_tasks_exits_1(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_pending(
        repo,
        "0001",
        status="completed",
        completed_at="2026-04-27T14:00:00Z",
    )
    monkeypatch.setenv("AGENT_ID", "te-claude")
    monkeypatch.setenv("AGENT_RUNTIME", "claude")
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 1
    assert "no pending tasks" in result.output


def test_claim_rejects_task_id_different_from_filename(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    path = repo / ".agents/tasks/0001.json"
    task = json.loads(path.read_text())
    task["id"] = "0002"
    path.write_text(json.dumps(task, indent=2) + "\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "mismatch id"], check=True)
    before = _head_sha(repo)
    _set_identity(monkeypatch)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "filename does not match" in result.output
    assert _head_sha(repo) == before


def test_claim_missing_agents_dir_exits_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("AGENT_ID", "te-claude")
    monkeypatch.setenv("AGENT_RUNTIME", "claude")
    result = runner.invoke(app, ["claim", str(tmp_path)])
    assert result.exit_code == 1
    assert ".agents/tasks" in result.output


def test_claim_rejects_symlink_task_without_touching_target(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    target = tmp_path / "outside-task.json"
    target.write_text((repo / ".agents/tasks/0001.json").read_text())
    task = repo / ".agents/tasks/0001.json"
    task.unlink()
    task.symlink_to(target)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "symlink task"], check=True)
    before = target.read_bytes()
    head = _head_sha(repo)
    _set_identity(monkeypatch)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "unsafe task file" in result.output
    assert target.read_bytes() == before
    assert _head_sha(repo) == head


def test_claim_rejects_symlinked_tasks_parent(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside-tasks"
    outside.mkdir()
    (outside / "0001.json").write_text(
        json.dumps(
            {
                "id": "0001",
                "subject": "outside",
                "status": "pending",
                "created_at": "2026-04-27T13:00:00Z",
            }
        )
        + "\n"
    )
    tasks = repo / ".agents/tasks"
    (tasks / ".gitkeep").unlink()
    tasks.rmdir()
    tasks.symlink_to(outside, target_is_directory=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "symlink tasks"], check=True)
    _set_identity(monkeypatch)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "unsafe task directory chain" in result.output
    assert json.loads((outside / "0001.json").read_text())["status"] == "pending"


def test_claim_rejects_symlinked_agents_parent(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside-agents"
    shutil.copytree(repo / ".agents", outside)
    shutil.rmtree(repo / ".agents")
    (repo / ".agents").symlink_to(outside, target_is_directory=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "symlink agents"], check=True)
    _set_identity(monkeypatch)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "unsafe task directory chain" in result.output


def test_claim_rejects_hardlinked_or_world_writable_task(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    task = repo / ".agents/tasks/0001.json"
    alias = repo.parent / "task-alias.json"
    task.replace(alias)
    task.hardlink_to(alias)
    _set_identity(monkeypatch)

    hardlink = runner.invoke(app, ["claim", str(repo)])

    assert hardlink.exit_code == 1
    assert "unsafe task file" in hardlink.output
    assert json.loads(alias.read_text())["status"] == "pending"

    task.unlink()
    task.write_bytes(alias.read_bytes())
    task.chmod(0o666)
    writable = runner.invoke(app, ["claim", str(repo)])
    assert writable.exit_code == 1
    assert "unsafe task file" in writable.output


def test_claim_rejects_fifo_swap_without_blocking(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    original_clean = cli._require_clean_worktree

    def swap_after_clean(target: Path) -> None:
        original_clean(target)
        task = target / ".agents/tasks/0001.json"
        task.unlink()
        task.parent.joinpath("0001.json").unlink(missing_ok=True)
        os.mkfifo(task)

    monkeypatch.setattr(cli, "_require_clean_worktree", swap_after_clean)
    _set_identity(monkeypatch)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "unsafe task file" in result.output


def test_claim_refuses_dirty_worktree_without_mutating_task(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    before_head = _git_log(repo)
    (repo / "unrelated.txt").write_text("user work\n")
    monkeypatch.setenv("AGENT_ID", "te-codex")
    monkeypatch.setenv("AGENT_RUNTIME", "codex")

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "working tree is not clean" in result.output
    assert _read_task(repo, "0001")["status"] == "pending"
    assert _git_log(repo) == before_head
    assert (repo / "unrelated.txt").read_text() == "user work\n"


def test_claim_remote_authority_allows_only_one_winner(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, clone_b = _remote_clones(repo)

    monkeypatch.setenv("AGENT_ID", "te-claude")
    monkeypatch.setenv("AGENT_RUNTIME", "claude")
    first = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"])
    assert first.exit_code == 0, first.output

    monkeypatch.setenv("AGENT_ID", "te-codex")
    monkeypatch.setenv("AGENT_RUNTIME", "codex")
    before = _head_sha(clone_b)
    result = runner.invoke(app, ["claim", str(clone_b), "--remote", "origin"])

    assert result.exit_code == 1
    assert "no pending tasks" in result.output
    assert _head_sha(clone_b) == before
    assert _read_task(clone_b, "0001")["status"] == "pending"


def test_claim_remote_race_preserves_losing_commit_without_overriding_authority(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, clone_b = _remote_clones(repo)
    _set_identity(monkeypatch, "te-claude", "claude")
    winner = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"])
    assert winner.exit_code == 0, winner.output
    winner_sha = _remote_claim_sha(clone_a, "0001")

    original_query = cli._query_remote_claims
    stale_once = True

    def stale_query(
        target: Path, remote: str, pattern: str = "*"
    ) -> tuple[dict[str, str] | None, str]:
        nonlocal stale_once
        if target == clone_b and pattern == "*" and stale_once:
            stale_once = False
            return {}, ""
        return original_query(target, remote, pattern)

    monkeypatch.setattr(cli, "_query_remote_claims", stale_query)
    _set_identity(monkeypatch, "te-codex", "codex")
    loser = runner.invoke(app, ["claim", str(clone_b), "--remote", "origin"])

    assert loser.exit_code == 1
    assert "coordination ref did not confirm claim" in loser.output
    assert _read_task(clone_b, "0001")["claimed_by"] == "te-codex"
    assert _remote_claim_sha(clone_b, "0001") == winner_sha


def test_different_tasks_use_independent_remote_authority_refs(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    _add_pending(repo, "0002")
    clone_a, clone_b = _remote_clones(repo)
    _set_identity(monkeypatch, "te-claude", "claude")
    first = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"])
    assert first.exit_code == 0, first.output

    _set_identity(monkeypatch, "te-codex", "codex")
    second = runner.invoke(app, ["claim", str(clone_b), "--remote", "origin"])

    assert second.exit_code == 0, second.output
    assert "0002" in second.output
    assert _remote_claim_sha(clone_a, "0001")
    assert _remote_claim_sha(clone_b, "0002")


def test_linked_worktrees_share_local_claim_authority(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    linked = repo.parent / f"{repo.name}-linked"
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "worktree",
            "add",
            "-q",
            "-b",
            "agent/te/codex/linked-claim",
            str(linked),
            "HEAD",
        ],
        check=True,
    )
    _set_identity(monkeypatch, "te-claude", "claude")
    first = runner.invoke(app, ["claim", str(repo)])
    assert first.exit_code == 0, first.output

    _set_identity(monkeypatch, "te-codex", "codex")
    before = _head_sha(linked)
    second = runner.invoke(app, ["claim", str(linked)])

    assert second.exit_code == 1
    assert "no pending tasks" in second.output
    assert _head_sha(linked) == before


def test_accepted_push_with_client_error_is_confirmed_by_remote_reread(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, _clone_b = _remote_clones(repo)
    _set_identity(monkeypatch)
    original_git = cli._git

    def ambiguous_git(
        target: Path, *arguments: str, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        completed = original_git(target, *arguments, check=check)
        if arguments and arguments[0] == "push" and completed.returncode == 0:
            return subprocess.CompletedProcess(
                completed.args,
                1,
                completed.stdout,
                "simulated client-side transport error",
            )
        return completed

    monkeypatch.setattr(cli, "_git", ambiguous_git)
    result = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"])

    assert result.exit_code == 0, result.output
    assert _remote_claim_sha(clone_a, "0001") == _head_sha(clone_a)


def test_remote_repository_requires_explicit_authority_before_mutation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    remote = repo.parent / f"{repo.name}-authority.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(remote)],
        check=True,
    )
    _set_identity(monkeypatch)
    before = _head_sha(repo)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "choose the canonical coordination remote" in result.output
    assert _head_sha(repo) == before
    assert _read_task(repo, "0001")["status"] == "pending"


def test_relative_coordination_remote_is_rejected_before_mutation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "../authority.git"],
        check=True,
    )
    _set_identity(monkeypatch)
    before = _head_sha(repo)

    result = runner.invoke(app, ["claim", str(repo), "--remote", "origin"])

    assert result.exit_code == 1
    assert "absolute, credential-free" in result.output
    assert _head_sha(repo) == before


def test_url_rewrite_with_credentials_is_rejected_without_leaking_secret(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "https://example.invalid/x.git"],
        check=True,
    )
    secret = "top-secret-token"
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "config",
            f"url.https://{secret}@example.invalid/.insteadOf",
            "https://example.invalid/",
        ],
        check=True,
    )
    _set_identity(monkeypatch)

    result = runner.invoke(app, ["claim", str(repo), "--remote", "origin"])

    assert result.exit_code == 1
    assert "rewrite rules" in result.output
    assert secret not in result.output


@pytest.mark.parametrize(
    "url",
    [
        "https://token@example.invalid/x.git",
        "https://user:password@example.invalid/x.git",
        "ssh://user:password@example.invalid/x.git",
        "https://example.invalid/x.git?token=secret",
        "https://example.invalid/x.git#secret",
        "ext::sh -c harmless-placeholder",
    ],
)
def test_direct_remote_credentials_and_suffixes_are_rejected_before_mutation(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    _add_pending(repo, "0001")
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", url],
        check=True,
    )
    _set_identity(monkeypatch)
    before = _head_sha(repo)

    result = runner.invoke(app, ["claim", str(repo), "--remote", "origin"])

    assert result.exit_code == 1
    assert "absolute, credential-free" in result.output
    assert "password" not in result.output
    assert "token=" not in result.output
    assert _head_sha(repo) == before


def test_ipv6_remote_identity_preserves_host_boundaries() -> None:
    assert cli._normalize_remote_url("ssh://git@[2001:db8::1]:2222/org/repo.git") == (
        "ssh://git@[2001:db8::1]:2222/org/repo.git"
    )


def test_unreachable_coordination_remote_fails_before_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = repo.parent / "missing.git"
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "origin",
            str(missing),
        ],
        check=True,
    )
    _add_pending(
        repo,
        "0001",
        coordination_authority=cli._coordination_remote_identity(repo, "origin"),
    )
    _set_identity(monkeypatch)
    before = _head_sha(repo)

    result = runner.invoke(app, ["claim", str(repo), "--remote", "origin"])

    assert result.exit_code == 1
    assert "could not read canonical coordination remote" in result.output
    assert _head_sha(repo) == before


def test_task_authority_rejects_fork_remote_before_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, _clone_b = _remote_clones(repo)
    fork = repo.parent / f"{repo.name}-fork.git"
    subprocess.run(["git", "init", "--bare", "-q", str(fork)], check=True)
    subprocess.run(
        ["git", "-C", str(clone_a), "remote", "add", "fork", str(fork)],
        check=True,
    )
    _set_identity(monkeypatch)
    before = _head_sha(clone_a)

    result = runner.invoke(app, ["claim", str(clone_a), "--remote", "fork"])

    assert result.exit_code == 1
    assert "task coordination authority does not match" in result.output
    assert _head_sha(clone_a) == before


def test_mismatched_fetch_and_push_urls_fail_before_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, _clone_b = _remote_clones(repo)
    other = repo.parent / f"{repo.name}-other.git"
    subprocess.run(["git", "init", "--bare", "-q", str(other)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(clone_a),
            "remote",
            "set-url",
            "--push",
            "origin",
            str(other),
        ],
        check=True,
    )
    _set_identity(monkeypatch)
    before = _head_sha(clone_a)

    result = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"])

    assert result.exit_code == 1
    assert "identical fetch and push URL" in result.output
    assert _head_sha(clone_a) == before


def test_claim_commits_only_task_when_unrelated_work_appears_after_clean_check(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    monkeypatch.setenv("AGENT_ID", "te-codex")
    monkeypatch.setenv("AGENT_RUNTIME", "codex")
    original_write = cli._write_task

    def write_with_concurrent_user_work(
        directory: cli.TaskDirectory,
        record: cli.TaskRecord,
        task: dict[str, Any],
    ) -> str:
        rendered = original_write(directory, record, task)
        unrelated = repo / "unrelated.txt"
        unrelated.write_text("user work\n")
        subprocess.run(
            ["git", "-C", str(repo), "add", str(unrelated)],
            check=True,
        )
        return rendered

    monkeypatch.setattr(cli, "_write_task", write_with_concurrent_user_work)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 0, result.output
    committed_paths = subprocess.run(
        ["git", "-C", str(repo), "show", "--pretty=format:", "--name-only", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert committed_paths == [".agents/tasks/0001.json"]
    assert (repo / "unrelated.txt").read_text() == "user work\n"
    assert "A  unrelated.txt" in _git_status(repo)


def test_claim_rejects_task_content_changed_before_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    before_head = _head_sha(repo)
    monkeypatch.setenv("AGENT_ID", "te-codex")
    monkeypatch.setenv("AGENT_RUNTIME", "codex")
    original_write = cli._write_task

    def write_then_change_task(
        directory: cli.TaskDirectory,
        record: cli.TaskRecord,
        task: dict[str, Any],
    ) -> str:
        rendered = original_write(directory, record, task)
        changed = json.loads(rendered)
        changed["subject"] = "concurrent edit"
        path = repo / ".agents/tasks" / record.name
        path.write_text(json.dumps(changed, indent=2) + "\n")
        return rendered

    monkeypatch.setattr(cli, "_write_task", write_then_change_task)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "task changed concurrently before commit" in result.output
    assert _head_sha(repo) == before_head
    assert _read_task(repo, "0001")["subject"] == "concurrent edit"


def test_claim_head_update_is_exact_compare_and_swap(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    before = _head_sha(repo)
    monkeypatch.setenv("AGENT_ID", "te-codex")
    monkeypatch.setenv("AGENT_RUNTIME", "codex")
    original = cli._git_plumbing
    advanced: str | None = None

    def advance_before_cas(
        target: Path,
        *arguments: str,
        input_data: bytes | None = None,
        environment: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        nonlocal advanced
        if arguments and arguments[0] == "update-ref" and advanced is None:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "commit",
                    "--allow-empty",
                    "-q",
                    "-m",
                    "concurrent head advance",
                ],
                check=True,
            )
            advanced = _head_sha(repo)
        return original(
            target,
            *arguments,
            input_data=input_data,
            environment=environment,
        )

    monkeypatch.setattr(cli, "_git_plumbing", advance_before_cas)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "HEAD changed concurrently" in result.output
    assert advanced is not None and advanced != before
    assert _head_sha(repo) == advanced
    committed = json.loads(
        subprocess.run(
            ["git", "-C", str(repo), "show", "HEAD:.agents/tasks/0001.json"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert committed["status"] == "pending"
    assert _read_task(repo, "0001")["status"] == "claimed"


# --- list -------------------------------------------------------------------


def test_list_empty_repo_no_output(repo: Path) -> None:
    result = runner.invoke(app, ["list", str(repo)])
    assert result.exit_code == 0
    assert result.output.strip() == ""


def test_list_shows_all_tasks_with_header(repo: Path) -> None:
    _add_pending(repo, "0001")
    _add_pending(
        repo,
        "0002",
        status="claimed",
        claimed_by="te-claude",
        runtime="claude",
        claimed_at="2026-04-27T13:01:00Z",
    )
    result = runner.invoke(app, ["list", str(repo)])
    assert result.exit_code == 0
    lines = result.output.strip().splitlines()
    assert lines[0].startswith("id")
    assert "status" in lines[0]
    assert any("0001" in line and "pending" in line for line in lines[1:])
    assert any("0002" in line and "claimed" in line and "te-claude" in line for line in lines[1:])


def test_list_status_filter(repo: Path) -> None:
    _add_pending(repo, "0001")
    _add_pending(repo, "0002", status="claimed", claimed_by="x", runtime="claude")
    _add_pending(
        repo,
        "0003",
        status="completed",
        claimed_by="x",
        runtime="claude",
        claimed_at="2026-04-27T13:01:00Z",
        completed_at="2026-04-27T13:02:00Z",
    )
    result = runner.invoke(app, ["list", str(repo), "--status", "claimed"])
    assert result.exit_code == 0
    assert "0002" in result.output
    assert "0001" not in result.output
    assert "0003" not in result.output


def test_list_missing_agents_dir_exits_1(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    result = runner.invoke(app, ["list", str(tmp_path)])
    assert result.exit_code == 1


def test_list_rejects_symlink_task_without_disclosing_target(repo: Path, tmp_path: Path) -> None:
    secret = "do-not-print-this-secret"
    outside = tmp_path / "outside.json"
    outside.write_text(secret)
    task = repo / ".agents/tasks/0001.json"
    task.symlink_to(outside)

    result = runner.invoke(app, ["list", str(repo)])

    assert result.exit_code == 1
    assert "unsafe task file" in result.output
    assert secret not in result.output


# --- complete ---------------------------------------------------------------


def test_complete_marks_claimed_task_done(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch, "te-claude", "claude")
    claimed = runner.invoke(app, ["claim", str(repo)])
    assert claimed.exit_code == 0, claimed.output
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Stale Human")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "stale-human@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Stale Coordinator")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "stale-app@example.invalid")
    result = runner.invoke(app, ["complete", str(repo), "0001"])
    assert result.exit_code == 0, result.output
    assert "0001" in result.output

    task = _read_task(repo, "0001")
    assert task["status"] == "completed"
    assert task["completed_at"].endswith("Z")
    # Earlier claim metadata preserved
    assert task["claimed_by"] == "te-claude"
    assert task["runtime"] == "claude"
    assert "task 0001: completed" in _git_log(repo)
    assert _latest_commit_format(repo, "%an <%ae>%n%cn <%ce>").splitlines() == [
        "claude-agent <noreply@anthropic.com>",
        "claude-agent <noreply@anthropic.com>",
    ]
    trailers = _parsed_trailers(repo)
    assert "Verified-by: agentic-task complete — task schema validated" in trailers
    assert "Co-Authored-By: Test Model 1 <noreply@anthropic.com>" in trailers


def test_complete_unknown_id_exits_1(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_identity(monkeypatch)
    result = runner.invoke(app, ["complete", str(repo), "9999"])
    assert result.exit_code == 1
    assert "9999" in result.output


def test_complete_rejects_symlink_task_without_touching_target(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch)
    assert runner.invoke(app, ["claim", str(repo)]).exit_code == 0
    task = repo / ".agents/tasks/0001.json"
    outside = tmp_path / "claimed-outside.json"
    outside.write_bytes(task.read_bytes())
    task.unlink()
    task.symlink_to(outside)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "symlink claimed task"], check=True)
    before = outside.read_bytes()

    result = runner.invoke(app, ["complete", str(repo), "0001"])

    assert result.exit_code == 1
    assert "unsafe task file" in result.output
    assert outside.read_bytes() == before


def test_complete_rejects_invalid_task_id_before_path_lookup(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_identity(monkeypatch)
    result = runner.invoke(app, ["complete", str(repo), "../1"])
    assert result.exit_code == 2
    assert "exactly four digits" in result.output


def test_complete_refuses_dirty_worktree_without_mutating_task(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch)
    claimed = runner.invoke(app, ["claim", str(repo)])
    assert claimed.exit_code == 0, claimed.output
    before_head = _git_log(repo)
    (repo / "unrelated.txt").write_text("user work\n")

    result = runner.invoke(app, ["complete", str(repo), "0001"])

    assert result.exit_code == 1
    assert "working tree is not clean" in result.output
    assert _read_task(repo, "0001")["status"] == "claimed"
    assert _git_log(repo) == before_head
    assert (repo / "unrelated.txt").read_text() == "user work\n"


@pytest.mark.parametrize(
    ("agent_id", "runtime"),
    [("other-codex", "codex"), ("te-codex", "claude")],
)
def test_complete_rejects_wrong_owner_or_runtime_without_mutation(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_id: str,
    runtime: str,
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch)
    claimed = runner.invoke(app, ["claim", str(repo)])
    assert claimed.exit_code == 0, claimed.output
    before = _head_sha(repo)
    authority_before = cli._local_claims(repo)["0001"]
    _set_identity(monkeypatch, agent_id, runtime)

    result = runner.invoke(app, ["complete", str(repo), "0001"])

    assert result.exit_code == 1
    assert "owned by another" in result.output
    assert _head_sha(repo) == before
    assert cli._local_claims(repo)["0001"] == authority_before
    assert _read_task(repo, "0001")["status"] == "claimed"


def test_complete_rejects_local_claim_identity_drift_without_mutation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch)
    assert runner.invoke(app, ["claim", str(repo)]).exit_code == 0
    task = _read_task(repo, "0001")
    task["claimed_at"] = "2026-04-27T15:00:00Z"
    path = repo / ".agents/tasks/0001.json"
    path.write_text(json.dumps(task, indent=2) + "\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "drift claim identity"], check=True)
    before = _head_sha(repo)
    authority_before = cli._local_claims(repo)["0001"]

    result = runner.invoke(app, ["complete", str(repo), "0001"])

    assert result.exit_code == 1
    assert "identity differs" in result.output
    assert _head_sha(repo) == before
    assert cli._local_claims(repo)["0001"] == authority_before


def test_remote_authority_ignores_stale_local_claim_ref(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, _clone_b = _remote_clones(repo)
    stale = _head_sha(clone_a)
    subprocess.run(
        [
            "git",
            "-C",
            str(clone_a),
            "update-ref",
            "refs/agentic-task/claims/0001",
            stale,
        ],
        check=True,
    )
    _set_identity(monkeypatch)

    result = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"])

    assert result.exit_code == 0, result.output
    assert _remote_claim_sha(clone_a, "0001") == _head_sha(clone_a)
    assert cli._local_claims(clone_a)["0001"] == stale


def test_completed_task_cannot_be_completed_again(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch)
    assert runner.invoke(app, ["claim", str(repo)]).exit_code == 0
    assert runner.invoke(app, ["complete", str(repo), "0001"]).exit_code == 0
    before = _head_sha(repo)
    authority_before = cli._local_claims(repo)["0001"]

    result = runner.invoke(app, ["complete", str(repo), "0001"])

    assert result.exit_code == 1
    assert "not in a completable state" in result.output
    assert _head_sha(repo) == before
    assert cli._local_claims(repo)["0001"] == authority_before


def test_complete_remote_ref_advances_from_authoritative_claim(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, _clone_b = _remote_clones(repo)
    _set_identity(monkeypatch)

    claimed = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"])
    assert claimed.exit_code == 0, claimed.output
    claim_sha = _head_sha(clone_a)
    result = runner.invoke(app, ["complete", str(clone_a), "0001", "--remote", "origin"])

    assert result.exit_code == 0, result.output
    completed_sha = _head_sha(clone_a)
    assert completed_sha != claim_sha
    remote_sha = subprocess.run(
        [
            "git",
            "-C",
            str(clone_a),
            "ls-remote",
            "--heads",
            "origin",
            "refs/heads/agentic-task/claims/0001",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()[0]
    assert remote_sha == completed_sha


def test_stale_completion_cannot_overwrite_authoritative_remote_ref(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, clone_b = _remote_clones(repo)
    _set_identity(monkeypatch)
    claimed = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"])
    assert claimed.exit_code == 0, claimed.output
    claim_sha = _remote_claim_sha(clone_a, "0001")
    subprocess.run(
        [
            "git",
            "-C",
            str(clone_b),
            "fetch",
            "-q",
            "origin",
            "refs/heads/agentic-task/claims/0001",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(clone_b),
            "switch",
            "-q",
            "-c",
            "agent/te/codex/stale-completion",
            "FETCH_HEAD",
        ],
        check=True,
    )
    # Runtime-bound identity makes simultaneous idempotent completions converge
    # to one commit SHA. Give the stale branch a distinct parent so this test
    # exercises a genuinely divergent completion attempting the CAS update.
    subprocess.run(
        [
            "git",
            "-C",
            str(clone_b),
            "commit",
            "--allow-empty",
            "-q",
            "-m",
            "diverge stale completion branch",
        ],
        check=True,
    )
    completed = runner.invoke(app, ["complete", str(clone_a), "0001", "--remote", "origin"])
    assert completed.exit_code == 0, completed.output
    winner_sha = _remote_claim_sha(clone_a, "0001")

    original_authority = cli._authoritative_claims

    def stale_authority(target: Path, remote: str | None) -> dict[str, str]:
        if target == clone_b:
            return {"0001": claim_sha}
        return original_authority(target, remote)

    monkeypatch.setattr(cli, "_authoritative_claims", stale_authority)
    stale = runner.invoke(app, ["complete", str(clone_b), "0001", "--remote", "origin"])

    assert stale.exit_code == 1
    assert "coordination ref did not confirm completion" in stale.output
    assert _remote_claim_sha(clone_b, "0001") == winner_sha
    assert _read_task(clone_b, "0001")["status"] == "completed"


def test_claim_disables_repository_hooks_and_signing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    marker = repo.parent / f"{repo.name}-untrusted-process-ran"
    hooks = repo / "candidate-hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text(f"#!/bin/sh\nprintf ran > {marker}\nexit 91\n")
    hook.chmod(0o700)
    signer = repo / "candidate-signer"
    signer.write_text(f"#!/bin/sh\nprintf ran > {marker}\nexit 92\n")
    signer.chmod(0o700)
    subprocess.run(
        ["git", "-C", str(repo), "add", "candidate-hooks/pre-commit", "candidate-signer"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "add hostile git programs"],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", str(hooks)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "commit.gpgSign", "true"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "gpg.program", str(signer)], check=True)
    _set_identity(monkeypatch)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 0, result.output
    assert not marker.exists()


def _remote_clones(repo: Path) -> tuple[Path, Path]:
    """Push the fixture repo to a bare remote and return two stale peers."""
    remote = repo.parent / f"{repo.name}-remote.git"
    clone_a = repo.parent / f"{repo.name}-clone-a"
    clone_b = repo.parent / f"{repo.name}-clone-b"
    subprocess.run(
        ["git", "init", "--bare", "-q", "-b", "main", str(remote)],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True)
    authority = cli._coordination_remote_identity(repo, "origin")
    task_files = sorted((repo / ".agents" / "tasks").glob("*.json"))
    for task_file in task_files:
        task = json.loads(task_file.read_text())
        task["coordination_authority"] = authority
        task_file.write_text(json.dumps(task, indent=2) + "\n")
    if task_files:
        subprocess.run(
            ["git", "-C", str(repo), "add", *[str(path) for path in task_files]],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "commit",
                "-q",
                "-m",
                "bind coordination authority",
            ],
            check=True,
        )
    subprocess.run(
        ["git", "-C", str(repo), "push", "-q", "-u", "origin", "main"],
        check=True,
    )
    subprocess.run(["git", "clone", "-q", str(remote), str(clone_a)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(clone_b)], check=True)
    for clone, name in ((clone_a, "agent-a"), (clone_b, "agent-b")):
        subprocess.run(
            ["git", "-C", str(clone), "config", "user.email", f"{name}@test.invalid"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(clone), "config", "user.name", name],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(clone), "config", "commit.gpgsign", "false"],
            check=True,
        )
    return clone_a, clone_b


def _head_sha(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _git_status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--short"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


# ── AGENT_MODEL binding (task 0014) ─────────────────────────────────────────


def test_claim_requires_agent_model(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch)
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 2
    assert "AGENT_MODEL" in result.output
    # fail-early: nothing was mutated
    assert _read_task(repo, "0001")["status"] == "pending"


def test_claim_rejects_cross_vendor_model_family(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """'Claude Opus 5' under a codex runtime is the measured §7 incident class."""
    _add_pending(repo, "0001")
    _set_identity(monkeypatch, runtime="codex")
    monkeypatch.setenv("AGENT_MODEL", "Claude Opus 5")
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 2
    assert "claude model family" in result.output
    assert _read_task(repo, "0001")["status"] == "pending"


def test_claim_rejects_model_with_newline_trailer_injection(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch, runtime="claude")
    monkeypatch.setenv("AGENT_MODEL", "Claude Opus 5\nEvil-Trailer: yes")
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 2
    assert _read_task(repo, "0001")["status"] == "pending"


@pytest.mark.parametrize(
    ("runtime", "model", "agent_name", "email"),
    [
        ("claude", "Claude Opus 5", "claude-agent", "noreply@anthropic.com"),
        ("codex", "Codex GPT-5", "codex-agent", "noreply@openai.com"),
        ("mistral", "Mistral Large 3", "mistral-agent", "noreply@mistral.ai"),
    ],
)
def test_claim_binds_runtime_identity_and_exact_model(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    model: str,
    agent_name: str,
    email: str,
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch, agent_id=f"te-{runtime}", runtime=runtime)
    monkeypatch.setenv("AGENT_MODEL", model)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Stale Human")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "stale-human@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Stale Coordinator")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "stale-app@example.invalid")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2000-01-01T00:00:00 +0000")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00 +0000")
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 0, result.output
    assert _latest_commit_format(repo, "%an <%ae>%n%cn <%ce>").splitlines() == [
        f"{agent_name} <{email}>",
        f"{agent_name} <{email}>",
    ]
    assert "2000-01-01" not in _latest_commit_format(repo, "%aI%n%cI")
    assert f"Co-Authored-By: {model} <{email}>" in _parsed_trailers(repo)


def test_claim_explicit_id_leaves_lower_pending_task(repo, monkeypatch):
    _set_identity(monkeypatch)
    _add_pending(repo, "0017")
    _add_pending(repo, "0039")
    result = runner.invoke(app, ["claim", str(repo), "--task-id", "0039"])
    assert result.exit_code == 0, result.output
    assert _read_task(repo, "0017")["status"] == "pending"
    assert _read_task(repo, "0039")["status"] == "claimed"


@pytest.mark.parametrize(
    "selected", ["39", "../0039", "００３９", "0039\n", "0039/../0017", "٠٠٣٩", ""]
)
def test_claim_explicit_malformed_id_is_rejected_before_selection(repo, monkeypatch, selected):
    _set_identity(monkeypatch)
    _add_pending(repo, "0017")
    _add_pending(repo, "0039")
    before = _git_log(repo)
    files = {p: p.read_bytes() for p in (repo / ".agents/tasks").glob("*.json")}
    refs = subprocess.check_output(["git", "-C", str(repo), "show-ref"])
    result = runner.invoke(
        app, ["claim", str(repo), "--task-id", selected], catch_exceptions=False
    )
    assert result.exit_code == 2, result.output
    assert "--task-id must be exactly four ASCII digits" in result.output
    assert _git_log(repo) == before
    assert all(p.read_bytes() == data for p, data in files.items())
    assert subprocess.check_output(["git", "-C", str(repo), "show-ref"]) == refs
    assert subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain"]) == b""


def test_claim_explicit_missing_id_never_falls_back(repo, monkeypatch):
    _set_identity(monkeypatch)
    _add_pending(repo, "0017")
    before = _git_log(repo)
    refs = subprocess.check_output(["git", "-C", str(repo), "show-ref"])
    result = runner.invoke(
        app, ["claim", str(repo), "--task-id", "9999"], catch_exceptions=False
    )
    assert result.exit_code == 1, result.output
    assert "task 9999 is not available to claim" in result.output
    assert _git_log(repo) == before
    assert _read_task(repo, "0017")["status"] == "pending"
    assert subprocess.check_output(["git", "-C", str(repo), "show-ref"]) == refs
    assert subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain"]) == b""


@pytest.mark.parametrize("unavailable", ["authority", "completed"])
def test_claim_explicit_unavailable_never_falls_back(repo, monkeypatch, unavailable):
    _set_identity(monkeypatch)
    _add_pending(repo, "0017")
    _add_pending(repo, "0039", status="completed" if unavailable == "completed" else "pending")
    if unavailable == "authority":
        subprocess.run(["git", "-C", str(repo), "update-ref", "refs/agentic-task/claims/0039", "HEAD"], check=True)
    before = _git_log(repo)
    files = {p: p.read_bytes() for p in (repo / ".agents/tasks").glob("*.json")}
    refs = subprocess.check_output(["git", "-C", str(repo), "show-ref"])
    result = runner.invoke(
        app, ["claim", str(repo), "--task-id", "0039"], catch_exceptions=False
    )
    assert result.exit_code == 1, result.output
    assert "task 0039 is not available to claim" in result.output
    assert _git_log(repo) == before
    assert all(p.read_bytes() == data for p, data in files.items())
    assert subprocess.check_output(["git", "-C", str(repo), "show-ref"]) == refs


# ── abandon / re-claim record shape (task 0085) ─────────────────────────────


def _claimed_record(**overrides: Any) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": "0001",
        "subject": "task 0001",
        "status": "claimed",
        "claimed_by": "te-claude",
        "runtime": "claude",
        "claimed_at": "2026-10-01T08:00:00Z",
        "completed_at": None,
        "created_at": "2026-10-01T07:00:00Z",
        "updated_at": "2026-10-01T08:00:00Z",
    }
    task.update(overrides)
    return task


def _history_entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "claimed_by": "te-codex",
        "runtime": "codex",
        "claimed_at": "2026-09-01T08:00:00Z",
        "abandoned_at": "2026-09-20T08:00:00Z",
        "abandon_reason": "superseded by 0002",
    }
    entry.update(overrides)
    return entry


@pytest.mark.parametrize(
    "task",
    [
        # Records written before task 0085 carry none of the new fields.
        _claimed_record(status="abandoned"),
        _claimed_record(status="pending", claimed_by=None, runtime=None, claimed_at=None),
        _claimed_record(
            status="abandoned",
            abandoned_at="2026-10-02T08:00:00Z",
            abandon_reason="superseded by 0002",
        ),
        _claimed_record(claim_history=[_history_entry()]),
        _claimed_record(
            status="completed",
            completed_at="2026-10-03T08:00:00Z",
            claim_history=[_history_entry(abandoned_at=None, abandon_reason=None)],
        ),
    ],
)
def test_task_schema_accepts_abandon_fields_and_legacy_records(task: dict[str, Any]) -> None:
    cli.validate_task(task)


@pytest.mark.parametrize(
    "task",
    [
        _claimed_record(status="abandoned", abandoned_at="2026-10-02T08:00:00Z"),
        _claimed_record(status="abandoned", abandon_reason="no time"),
        _claimed_record(abandoned_at="2026-10-02T08:00:00Z", abandon_reason="still claimed"),
        _claimed_record(
            status="abandoned",
            claimed_by=None,
            runtime=None,
            claimed_at=None,
            abandoned_at="2026-10-02T08:00:00Z",
            abandon_reason="no claimant",
        ),
        _claimed_record(
            status="abandoned", abandoned_at="2026-10-02T08:00:00Z", abandon_reason=" \n\t"
        ),
        _claimed_record(
            status="abandoned", abandoned_at="2026-10-02T08:00:00Z", abandon_reason="x" * 1001
        ),
        _claimed_record(claim_history=[{**_history_entry(), "extra": True}]),
        _claimed_record(
            claim_history=[{k: v for k, v in _history_entry().items() if k != "abandoned_at"}]
        ),
        _claimed_record(claim_history=[_history_entry(abandon_reason="")]),
        _claimed_record(claim_history=_history_entry()),
    ],
)
def test_task_schema_rejects_malformed_abandon_fields(task: dict[str, Any]) -> None:
    with pytest.raises(cli.ValidationError):
        cli.validate_task(task)


# ── abandon (task 0085) ─────────────────────────────────────────────────────

REASON = "superseded by 0002"


def _abandon(repo: Path, task_id: str = "0001", *extra: str, reason: str | None = REASON):
    arguments = ["abandon", str(repo), task_id, *extra]
    if reason is not None:
        arguments += ["--reason", reason]
    return runner.invoke(app, arguments)


def _refs(repo: Path) -> bytes:
    """Every ref except remote-tracking ones, which reading the authority fetches into."""
    shown = subprocess.run(
        ["git", "-C", str(repo), "show-ref"], capture_output=True, check=False
    ).stdout
    return b"".join(
        line for line in shown.splitlines(keepends=True) if b" refs/remotes/" not in line
    )


def _state(repo: Path) -> tuple[str, bytes, bytes, str]:
    task = repo / ".agents/tasks/0001.json"
    return _head_sha(repo), _refs(repo), task.read_bytes(), _git_status(repo)


def test_abandon_remote_records_reason_and_swaps_the_claim_ref(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, _clone_b = _remote_clones(repo)
    _set_identity(monkeypatch, "te-claude", "claude")
    assert runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"]).exit_code == 0
    claim_sha = _remote_claim_sha(clone_a, "0001")
    claimed = _read_task(clone_a, "0001")

    result = _abandon(clone_a, "0001", "--remote", "origin", reason=f"  {REASON}  ")

    assert result.exit_code == 0, result.output
    assert result.output.strip().splitlines()[-1] == "0001"
    task = _read_task(clone_a, "0001")
    assert task["status"] == "abandoned"
    assert task["abandon_reason"] == REASON
    assert task["abandoned_at"].endswith("Z") and task["updated_at"] == task["abandoned_at"]
    for field in ("claimed_by", "runtime", "claimed_at", "created_at"):
        assert task[field] == claimed[field]
    head = _head_sha(clone_a)
    assert _remote_claim_sha(clone_a, "0001") == head
    assert _latest_commit_format(clone_a, "%P").strip() == claim_sha
    assert _latest_commit_format(clone_a, "%s").strip() == "task 0001: abandoned"
    assert _latest_commit_format(clone_a, "%an <%ae>").strip() == "claude-agent <noreply@anthropic.com>"
    assert "Verified-by: agentic-task abandon — task schema validated" in _parsed_trailers(clone_a)
    assert _git_status(clone_a) == ""


def test_abandon_local_only_swaps_the_common_directory_ref(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch)
    assert runner.invoke(app, ["claim", str(repo)]).exit_code == 0
    claim_sha = cli._local_claims(repo)["0001"]

    result = _abandon(repo)

    assert result.exit_code == 0, result.output
    assert cli._local_claims(repo)["0001"] == _head_sha(repo) != claim_sha
    assert _read_task(repo, "0001")["status"] == "abandoned"


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("other-agent", "owned by another"),
        ("other-runtime", "owned by another"),
        ("pending", "has no authoritative claim"),
        ("abandoned", "not in a claimed state"),
        ("completed", "not in a claimed state"),
    ],
)
def test_abandon_refuses_without_changing_anything(
    repo: Path, monkeypatch: pytest.MonkeyPatch, case: str, message: str
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch, "te-codex", "codex")
    if case != "pending":
        assert runner.invoke(app, ["claim", str(repo)]).exit_code == 0
    if case == "abandoned":
        assert _abandon(repo).exit_code == 0
    if case == "completed":
        assert runner.invoke(app, ["complete", str(repo), "0001"]).exit_code == 0
    if case == "other-agent":
        _set_identity(monkeypatch, "other-codex", "codex")
    if case == "other-runtime":
        _set_identity(monkeypatch, "te-codex", "claude")
    before = _state(repo)

    result = _abandon(repo)

    assert result.exit_code == 1, result.output
    assert message in result.output
    assert _state(repo) == before


@pytest.mark.parametrize("reason", [None, "", "   ", "two\nlines", "x" * 1001])
def test_abandon_refuses_a_missing_or_malformed_reason_before_anything(
    repo: Path, monkeypatch: pytest.MonkeyPatch, reason: str | None
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch)
    assert runner.invoke(app, ["claim", str(repo)]).exit_code == 0
    before = _state(repo)

    result = _abandon(repo, reason=reason)

    assert result.exit_code == 2, result.output
    assert "--reason" in result.output
    assert _state(repo) == before


def _move_remote_claim(repo: Path, clone: Path) -> str:
    """Advance the remote claim ref past what ``repo`` has, keeping the claim record."""
    subprocess.run(
        ["git", "-C", str(clone), "fetch", "-q", "origin", "refs/heads/agentic-task/claims/0001"],
        check=True,
    )
    subprocess.run(["git", "-C", str(clone), "switch", "-q", "-c", "moved", "FETCH_HEAD"], check=True)
    subprocess.run(
        ["git", "-C", str(clone), "commit", "-q", "--allow-empty", "-m", "claim ref moved"], check=True
    )
    subprocess.run(
        ["git", "-C", str(clone), "push", "-q", "--force", "origin", "HEAD:refs/heads/agentic-task/claims/0001"],
        check=True,
    )
    return _head_sha(clone)


def test_abandon_refuses_a_moved_claim_ref_without_changing_anything(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, clone_b = _remote_clones(repo)
    _set_identity(monkeypatch)
    assert runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"]).exit_code == 0
    moved = _move_remote_claim(clone_a, clone_b)
    before = _state(clone_a)

    result = _abandon(clone_a, "0001", "--remote", "origin")

    assert result.exit_code == 1, result.output
    assert "not an ancestor of this worktree; refuse abandonment" in result.output
    assert _state(clone_a) == before
    assert _remote_claim_sha(clone_a, "0001") == moved


def test_abandon_lease_refuses_a_ref_that_moved_after_it_was_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, clone_b = _remote_clones(repo)
    _set_identity(monkeypatch)
    assert runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"]).exit_code == 0
    claim_sha = _remote_claim_sha(clone_a, "0001")
    original_publish = cli._publish_claim
    moved: list[str] = []

    def move_then_publish(*args: Any, **kwargs: Any) -> cli.PushResult:
        moved.append(_move_remote_claim(clone_a, clone_b))
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(cli, "_publish_claim", move_then_publish)
    result = _abandon(clone_a, "0001", "--remote", "origin")

    assert result.exit_code == 1, result.output
    assert "did not confirm abandonment" in result.output
    assert moved and _remote_claim_sha(clone_a, "0001") == moved[0] != claim_sha


# ── re-claim of an abandoned task (task 0085) ───────────────────────────────


def _goal_fields() -> dict[str, Any]:
    from agentic_task.goal_contract import goal_digest

    goal = {
        "schema_version": "1",
        "objective": "Exercise re-claim.",
        "scope": [".agents/tasks/0001.json"],
        "acceptance_criteria": ["The task can be claimed again."],
        "non_goals": [],
        "constraints": [],
    }
    return {"goal": goal, "goal_sha256": goal_digest(goal)}


def test_reclaim_swaps_from_the_abandonment_and_appends_history(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001", **_goal_fields())
    clone_a, _clone_b = _remote_clones(repo)
    _set_identity(monkeypatch, "te-codex", "codex")
    assert runner.invoke(app, ["claim", str(clone_a), "--remote", "origin"]).exit_code == 0
    first = _read_task(clone_a, "0001")
    assert _abandon(clone_a, "0001", "--remote", "origin").exit_code == 0
    abandoned = _read_task(clone_a, "0001")
    abandon_sha = _remote_claim_sha(clone_a, "0001")

    _set_identity(monkeypatch, "te-claude", "claude")
    result = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin", "--task-id", "0001"])

    assert result.exit_code == 0, result.output
    head = _head_sha(clone_a)
    assert _remote_claim_sha(clone_a, "0001") == head
    assert _latest_commit_format(clone_a, "%P").strip() == abandon_sha
    task = _read_task(clone_a, "0001")
    assert task["status"] == "claimed" and task["claimed_by"] == "te-claude"
    assert "abandoned_at" not in task and "abandon_reason" not in task
    assert task["claim_history"] == [
        {
            "claimed_by": "te-codex",
            "runtime": "codex",
            "claimed_at": first["claimed_at"],
            "abandoned_at": abandoned["abandoned_at"],
            "abandon_reason": REASON,
        }
    ]
    assert task["writer_goal_acknowledgement"] == {
        "agent_id": "te-claude",
        "runtime": "claude",
        "vendor": "anthropic",
        "goal_sha256": task["goal_sha256"],
        "acknowledged_at": task["claimed_at"],
    }

    # A second abandonment and re-claim appends; earlier entries are kept as they were.
    assert _abandon(clone_a, "0001", "--remote", "origin", reason="blocked on 0003").exit_code == 0
    second = _read_task(clone_a, "0001")
    _set_identity(monkeypatch, "te-codex", "codex")
    result = runner.invoke(app, ["claim", str(clone_a), "--remote", "origin", "--task-id", "0001"])
    assert result.exit_code == 0, result.output
    history = _read_task(clone_a, "0001")["claim_history"]
    assert history[0] == task["claim_history"][0]
    assert history[1] == {
        "claimed_by": "te-claude",
        "runtime": "claude",
        "claimed_at": task["claimed_at"],
        "abandoned_at": second["abandoned_at"],
        "abandon_reason": "blocked on 0003",
    }
    assert _read_task(clone_a, "0001")["writer_goal_acknowledgement"]["agent_id"] == "te-codex"


def test_default_claim_never_selects_an_abandoned_task(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    _set_identity(monkeypatch)
    assert runner.invoke(app, ["claim", str(repo)]).exit_code == 0
    assert _abandon(repo).exit_code == 0
    before = _state(repo)
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 1 and "no pending tasks" in result.output
    assert _state(repo) == before
    _add_pending(repo, "0002")
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 0, result.output
    assert result.output.strip().splitlines()[-1] == "0002"
    assert _read_task(repo, "0001")["status"] == "abandoned"


@pytest.mark.parametrize("case", ["authority-claimed", "no-authority", "local-drift"])
def test_reclaim_refuses_without_an_exact_authoritative_abandonment(
    repo: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _set_identity(monkeypatch)
    if case == "no-authority":
        _add_pending(
            repo,
            "0001",
            status="abandoned",
            claimed_by="te-codex",
            runtime="codex",
            claimed_at="2026-04-27T13:00:00Z",
        )
        message = "no authority ref to swap from"
    else:
        _add_pending(repo, "0001")
        assert runner.invoke(app, ["claim", str(repo)]).exit_code == 0
        claim_sha = cli._local_claims(repo)["0001"]
        assert _abandon(repo).exit_code == 0
        if case == "authority-claimed":
            subprocess.run(
                ["git", "-C", str(repo), "update-ref", "refs/agentic-task/claims/0001", claim_sha],
                check=True,
            )
            message = "its authority ref records claimed"
        else:
            task = _read_task(repo, "0001")
            task["abandon_reason"] = "rewritten locally"
            (repo / ".agents/tasks/0001.json").write_text(json.dumps(task, indent=2) + "\n")
            subprocess.run(["git", "-C", str(repo), "commit", "-qam", "drift"], check=True)
            message = "differs from its authoritative abandonment"
    before = _state(repo)

    result = runner.invoke(app, ["claim", str(repo), "--task-id", "0001"])

    assert result.exit_code == 1, result.output
    assert message in result.output
    assert _state(repo) == before


# ── doctor: stale claims (task 0085) ────────────────────────────────────────

DOCTOR_NOW = "2026-10-21T00:00:00Z"


def _claimed_task(repo: Path, task_id: str, claimed_at: str, **overrides: Any) -> None:
    fields: dict[str, Any] = {
        "status": "claimed",
        "claimed_by": "te-codex",
        "runtime": "codex",
        "claimed_at": claimed_at,
        "updated_at": claimed_at,
    }
    fields.update(overrides)
    _add_pending(repo, task_id, **fields)


def _stale(repo: Path, *extra: str) -> list[dict[str, str]]:
    result = runner.invoke(app, ["doctor", str(repo), "--json", *extra])
    assert result.exit_code == 0, result.output
    return [f for f in json.loads(result.output) if f["code"] == "stale-claim"]


@pytest.fixture
def _doctor_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime

    fixed = datetime.fromisoformat(DOCTOR_NOW.replace("Z", "+00:00"))
    monkeypatch.setattr(cli, "_doctor_now", lambda: fixed)
    monkeypatch.delenv("AGENTIC_STALE_CLAIM_DAYS", raising=False)


def test_doctor_reports_stale_claims_by_claimant_and_age_without_mutation(
    repo: Path, _doctor_clock: None
) -> None:
    _claimed_task(repo, "0001", "2026-01-01T00:00:00Z")
    _claimed_task(repo, "0002", "2026-10-19T00:00:00Z")
    _claimed_task(repo, "0003", "2026-10-01T00:00:00Z", status="in_progress")
    _add_pending(repo, "0004")
    _add_pending(
        repo,
        "0005",
        status="completed",
        claimed_by="te-codex",
        runtime="codex",
        claimed_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-02T00:00:00Z",
    )
    before = (_head_sha(repo), _refs(repo), _git_status(repo))
    files = {p: p.read_bytes() for p in (repo / ".agents/tasks").glob("*.json")}

    stale = _stale(repo)
    human = runner.invoke(app, ["doctor", str(repo)])

    assert [f["message"].split()[1] for f in stale] == ["0001", "0003"]
    assert all(f["severity"] == "warning" for f in stale)
    assert "task 0001 claimed by te-codex (codex) has shown no progress for 293 days" in stale[0]["message"]
    assert "from claimed_at" in stale[0]["message"]
    assert "record from the working tree (no claim ref available)" in stale[0]["message"]
    assert "for 20 days" in stale[1]["message"]
    assert human.exit_code == 0, human.output
    assert "stale claims: threshold 14 days" in human.output
    assert "the live remote was not queried" in human.output
    assert "WARNING stale-claim: task 0001 claimed by te-codex" in human.output
    assert (_head_sha(repo), _refs(repo), _git_status(repo)) == before
    assert {p: p.read_bytes() for p in (repo / ".agents/tasks").glob("*.json")} == files


def test_doctor_stale_threshold_option_and_environment(
    repo: Path, monkeypatch: pytest.MonkeyPatch, _doctor_clock: None
) -> None:
    _claimed_task(repo, "0001", "2026-10-01T00:00:00Z")  # 20 days
    assert len(_stale(repo)) == 1
    assert _stale(repo, "--stale-days", "21") == []
    assert len(_stale(repo, "--stale-days", "19")) == 1
    monkeypatch.setenv("AGENTIC_STALE_CLAIM_DAYS", "30")
    assert _stale(repo) == []
    assert len(_stale(repo, "--stale-days", "5")) == 1  # the option wins
    for bad in ("0", "-3", "two weeks"):
        monkeypatch.setenv("AGENTIC_STALE_CLAIM_DAYS", bad)
        result = runner.invoke(app, ["doctor", str(repo), "--json"])
        assert result.exit_code == 2, result.output
        assert "AGENTIC_STALE_CLAIM_DAYS" in result.output
    monkeypatch.delenv("AGENTIC_STALE_CLAIM_DAYS")
    assert runner.invoke(app, ["doctor", str(repo), "--stale-days", "0"]).exit_code == 2


def test_doctor_counts_later_progress_on_the_record_or_a_local_claim_ref(
    repo: Path, _doctor_clock: None
) -> None:
    _claimed_task(repo, "0001", "2026-01-01T00:00:00Z", updated_at="2026-10-15T00:00:00Z")
    _claimed_task(repo, "0002", "2026-01-01T00:00:00Z")
    assert [f["message"].split()[1] for f in _stale(repo)] == ["0002"]
    environment = {
        **os.environ,
        "GIT_COMMITTER_DATE": "2026-10-18T00:00:00+0000",
        "GIT_AUTHOR_DATE": "2026-10-18T00:00:00+0000",
    }
    progress = subprocess.run(
        ["git", "-C", str(repo), "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "progress"],
        capture_output=True,
        text=True,
        check=True,
        env=environment,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", "refs/agentic-task/claims/0002", progress], check=True
    )
    assert _stale(repo) == []
    # A remote-tracking claim ref fetched earlier counts the same way, offline.
    subprocess.run(["git", "-C", str(repo), "update-ref", "-d", "refs/agentic-task/claims/0002"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", "refs/remotes/origin/agentic-task/claims/0002", progress],
        check=True,
    )
    assert _stale(repo) == []


def test_doctor_without_task_records_reports_no_stale_claims(tmp_path: Path) -> None:
    result = runner.invoke(app, ["doctor", str(tmp_path), "--json"])
    assert [f for f in json.loads(result.output) if f["code"].startswith("stale-claim")] == []


def _commit_record_off_branch(repo: Path, task: dict[str, Any], date: str) -> str:
    """A commit carrying ``task`` on top of HEAD, dated ``date``; worktree and index untouched."""
    environment = {
        **os.environ,
        "GIT_INDEX_FILE": str(repo / ".git" / "doctor-test-index"),
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
    }

    def git(*arguments: str, stdin: str | None = None) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *arguments],
            capture_output=True, text=True, check=True, env=environment, input=stdin,
        ).stdout.strip()

    blob = git("hash-object", "-w", "--stdin", stdin=json.dumps(task, indent=2) + "\n")
    git("read-tree", "HEAD")
    git("update-index", "--add", "--cacheinfo", f"100644,{blob},.agents/tasks/{task['id']}.json")
    tree = git("write-tree")
    commit = git("commit-tree", tree, "-p", "HEAD", "-m", f"claim {task['id']}")
    os.unlink(environment["GIT_INDEX_FILE"])
    return commit


def _record(task_id: str, status: str, **overrides: Any) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": task_id,
        "subject": f"task {task_id}",
        "status": status,
        "claimed_by": "te-codex",
        "runtime": "codex",
        "claimed_at": "2026-09-01T00:00:00Z",
        "completed_at": None,
        "created_at": "2026-08-31T00:00:00Z",
        "updated_at": "2026-09-01T00:00:00Z",
    }
    task.update(overrides)
    return task


@pytest.mark.parametrize("ref", ["refs/agentic-task/claims/0007", "refs/remotes/origin/agentic-task/claims/0007"])
def test_doctor_reports_a_claim_whose_record_exists_only_on_its_claim_ref(
    repo: Path, _doctor_clock: None, ref: str
) -> None:
    claim = _commit_record_off_branch(repo, _record("0007", "claimed"), "2026-09-01T00:00:00+0000")
    subprocess.run(["git", "-C", str(repo), "update-ref", ref, claim], check=True)
    before = (_head_sha(repo), _refs(repo), _git_status(repo))
    assert not (repo / ".agents/tasks/0007.json").exists()

    (stale,) = _stale(repo)

    assert stale["message"].startswith("task 0007 claimed by te-codex (codex) has shown no progress for 50 days")
    assert f"record from claim ref {ref}" in stale["message"]
    assert (_head_sha(repo), _refs(repo), _git_status(repo)) == before


def test_doctor_trusts_the_claim_ref_over_a_disagreeing_working_tree(
    repo: Path, _doctor_clock: None
) -> None:
    # The branch says blocked, the claim ref says claimed: the claim stands.
    _add_pending(repo, "0008", **_record("0008", "blocked"))
    blocked_claim = _commit_record_off_branch(repo, _record("0008", "claimed"), "2026-09-01T00:00:00+0000")
    # The branch says claimed, the claim ref says completed: nothing is live.
    _add_pending(repo, "0009", **_record("0009", "claimed"))
    done = _record("0009", "completed", completed_at="2026-09-02T00:00:00Z")
    completed_claim = _commit_record_off_branch(repo, done, "2026-09-02T00:00:00+0000")
    for task_id, sha in (("0008", blocked_claim), ("0009", completed_claim)):
        subprocess.run(
            ["git", "-C", str(repo), "update-ref", f"refs/agentic-task/claims/{task_id}", sha], check=True
        )

    stale = _stale(repo)

    assert [f["message"].split()[1] for f in stale] == ["0008"]
    assert "record from claim ref refs/agentic-task/claims/0008" in stale[0]["message"]


def test_doctor_falls_back_to_the_working_tree_only_without_a_claim_ref(
    repo: Path, _doctor_clock: None
) -> None:
    _add_pending(repo, "0010", **_record("0010", "claimed"))
    (stale,) = _stale(repo)
    assert "record from the working tree (no claim ref available)" in stale["message"]
    # Once a claim ref exists, its record decides, even when it is newer and live.
    fresh = _record("0010", "claimed", claimed_at="2026-10-20T00:00:00Z", updated_at="2026-10-20T00:00:00Z")
    sha = _commit_record_off_branch(repo, fresh, "2026-10-20T00:00:00+0000")
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/agentic-task/claims/0010", sha], check=True)
    assert _stale(repo) == []


def test_doctor_names_a_claim_ref_without_a_valid_record(repo: Path, _doctor_clock: None) -> None:
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/agentic-task/claims/0011", "HEAD"], check=True)
    result = runner.invoke(app, ["doctor", str(repo), "--json"])
    assert result.exit_code == 0, result.output
    unread = [f for f in json.loads(result.output) if f["code"] == "stale-claims-unread"]
    assert unread and "refs/agentic-task/claims/0011" in unread[0]["message"]


@pytest.mark.parametrize("tamper", ["goal", "claim_history"])
def test_reclaim_refuses_a_local_record_whose_claim_identity_was_rewritten(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tamper: str
) -> None:
    """Goals are immutable once claimed; a re-claim must not launder a rewrite.

    The local record is schema-valid and still abandoned with the same
    reason, so only the claim-identity comparison against the authoritative
    abandonment can refuse it (review of #232, P2-2).
    """
    from agentic_task.goal_contract import goal_digest

    _add_pending(repo, "0001", **_goal_fields())
    _set_identity(monkeypatch, "te-codex", "codex")
    assert runner.invoke(app, ["claim", str(repo)]).exit_code == 0
    assert _abandon(repo).exit_code == 0
    task = _read_task(repo, "0001")
    if tamper == "goal":
        task["goal"] = {**task["goal"], "objective": "A different, wider objective."}
        task["goal_sha256"] = goal_digest(task["goal"])
        task["writer_goal_acknowledgement"]["goal_sha256"] = task["goal_sha256"]
    else:
        task["claim_history"] = [
            {
                "claimed_by": "someone-else",
                "runtime": "claude",
                "claimed_at": "2026-04-01T00:00:00Z",
                "abandoned_at": None,
                "abandon_reason": None,
            }
        ]
    cli.validate_task(task)
    (repo / ".agents/tasks/0001.json").write_text(json.dumps(task, indent=2) + "\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", f"rewrite {tamper}"], check=True)
    authority_before = cli._local_claims(repo)["0001"]
    before = _state(repo)

    _set_identity(monkeypatch, "te-claude", "claude")
    result = runner.invoke(app, ["claim", str(repo), "--task-id", "0001"])

    assert result.exit_code == 1, result.output
    assert "local task identity differs from its authoritative claim" in result.output
    assert _state(repo) == before
    assert cli._local_claims(repo)["0001"] == authority_before
