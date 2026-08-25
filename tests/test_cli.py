"""End-to-end tests for the agentic-task CLI subcommands.

Each test gets a fresh tmp git repo (no remote) via the ``repo`` fixture.
``_try_push`` treats no-remote as success, so claim/complete commit locally
without needing a real upstream.

Source spec: docs/specs/tier2_multi_agent.md §A.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agentic_task import cli
from agentic_task.cli import app

runner = CliRunner()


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
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-q", "-m", "init"], check=True
    )
    return tmp_path


def _add_pending(repo: Path, task_id: str, **overrides: Any) -> None:
    task: dict[str, Any] = {
        "id": task_id,
        "subject": f"task {task_id}",
        "status": "pending",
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


# --- claim ------------------------------------------------------------------


def test_claim_picks_lowest_id_pending(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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


def test_claim_requires_agent_id(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    monkeypatch.delenv("AGENT_ID", raising=False)
    monkeypatch.setenv("AGENT_RUNTIME", "claude")
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 2
    assert "AGENT_ID" in result.output


def test_claim_requires_valid_runtime(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    monkeypatch.setenv("AGENT_ID", "te-claude")
    monkeypatch.setenv("AGENT_RUNTIME", "bard")
    result = runner.invoke(app, ["claim", str(repo)])
    assert result.exit_code == 2
    assert "AGENT_RUNTIME" in result.output


def test_claim_no_pending_tasks_exits_1(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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


def test_claim_missing_agents_dir_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("AGENT_ID", "te-claude")
    monkeypatch.setenv("AGENT_RUNTIME", "claude")
    result = runner.invoke(app, ["claim", str(tmp_path)])
    assert result.exit_code == 1
    assert ".agents/tasks" in result.output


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


def test_claim_real_push_race_keeps_local_claim_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    clone_a, clone_b = _remote_clones(repo)

    monkeypatch.setenv("AGENT_ID", "te-claude")
    monkeypatch.setenv("AGENT_RUNTIME", "claude")
    first = runner.invoke(app, ["claim", str(clone_a)])
    assert first.exit_code == 0, first.output

    monkeypatch.setenv("AGENT_ID", "te-codex")
    monkeypatch.setenv("AGENT_RUNTIME", "codex")
    result = runner.invoke(app, ["claim", str(clone_b)])

    assert result.exit_code == 1
    local_sha = _head_sha(clone_b)
    assert "push did not confirm claim" in result.output
    assert local_sha in result.output
    assert "rejected" in result.output
    assert _read_task(clone_b, "0001")["status"] == "claimed"
    assert _read_task(clone_b, "0001")["claimed_by"] == "te-codex"
    assert "claimed by te-codex" in _git_log(clone_b).splitlines()[0]


def test_claim_commits_only_task_when_unrelated_work_appears_after_clean_check(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_pending(repo, "0001")
    monkeypatch.setenv("AGENT_ID", "te-codex")
    monkeypatch.setenv("AGENT_RUNTIME", "codex")
    original_write = cli._write_task

    def write_with_concurrent_user_work(path: Path, task: dict[str, Any]) -> str:
        rendered = original_write(path, task)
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

    def write_then_change_task(path: Path, task: dict[str, Any]) -> str:
        rendered = original_write(path, task)
        changed = json.loads(rendered)
        changed["subject"] = "concurrent edit"
        path.write_text(json.dumps(changed, indent=2) + "\n")
        return rendered

    monkeypatch.setattr(cli, "_write_task", write_then_change_task)

    result = runner.invoke(app, ["claim", str(repo)])

    assert result.exit_code == 1
    assert "task changed concurrently before commit" in result.output
    assert _head_sha(repo) == before_head
    assert _read_task(repo, "0001")["subject"] == "concurrent edit"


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
    assert any(
        "0002" in line and "claimed" in line and "te-claude" in line
        for line in lines[1:]
    )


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


# --- complete ---------------------------------------------------------------


def test_complete_marks_claimed_task_done(repo: Path) -> None:
    _add_pending(
        repo,
        "0001",
        status="claimed",
        claimed_by="te-claude",
        runtime="claude",
        claimed_at="2026-04-27T13:01:00Z",
    )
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


def test_complete_unknown_id_exits_1(repo: Path) -> None:
    result = runner.invoke(app, ["complete", str(repo), "9999"])
    assert result.exit_code == 1
    assert "9999" in result.output


def test_complete_refuses_dirty_worktree_without_mutating_task(repo: Path) -> None:
    _add_pending(
        repo,
        "0001",
        status="claimed",
        claimed_by="te-codex",
        runtime="codex",
        claimed_at="2026-04-27T13:01:00Z",
    )
    before_head = _git_log(repo)
    (repo / "unrelated.txt").write_text("user work\n")

    result = runner.invoke(app, ["complete", str(repo), "0001"])

    assert result.exit_code == 1
    assert "working tree is not clean" in result.output
    assert _read_task(repo, "0001")["status"] == "claimed"
    assert _git_log(repo) == before_head
    assert (repo / "unrelated.txt").read_text() == "user work\n"


def test_complete_real_push_race_keeps_local_completion_commit(
    repo: Path
) -> None:
    _add_pending(
        repo,
        "0001",
        status="claimed",
        claimed_by="te-codex",
        runtime="codex",
        claimed_at="2026-04-27T13:01:00Z",
    )
    clone_a, clone_b = _remote_clones(repo)

    first = runner.invoke(app, ["complete", str(clone_a), "0001"])
    assert first.exit_code == 0, first.output
    result = runner.invoke(app, ["complete", str(clone_b), "0001"])

    assert result.exit_code == 1
    local_sha = _head_sha(clone_b)
    assert "push did not confirm completion" in result.output
    assert local_sha in result.output
    assert "rejected" in result.output
    assert _read_task(clone_b, "0001")["status"] == "completed"
    assert "task 0001: completed" in _git_log(clone_b).splitlines()[0]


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
