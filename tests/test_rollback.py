from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any, Mapping

import pytest

from agentic_task.rollback import (
    GitRollbackExecutor,
    HTTPSRollbackPublisher,
    RollbackError,
)


def _git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test User",
            "-c",
            "user.email=test@example.invalid",
            *arguments,
        ],
        cwd=repository,
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(repository),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
    )
    return completed.stdout.strip()


def _repository(tmp_path: Path) -> tuple[Path, str, str, str]:
    repository = tmp_path / "source"
    repository.mkdir()
    _git(repository, "init", "--quiet", "--initial-branch=main")
    (repository / "README.md").write_text("base\n")
    _git(repository, "add", "README.md")
    _git(repository, "commit", "--quiet", "-m", "base")
    _git(repository, "switch", "--quiet", "-c", "feature")
    (repository / "src").mkdir()
    (repository / "src" / "example.py").write_text("enabled = True\n")
    _git(repository, "add", "src/example.py")
    _git(repository, "commit", "--quiet", "-m", "feature")
    head = _git(repository, "rev-parse", "HEAD")
    _git(repository, "switch", "--quiet", "main")
    (repository / "main.txt").write_text("protected target\n")
    _git(repository, "add", "main.txt")
    _git(repository, "commit", "--quiet", "-m", "target")
    previous = _git(repository, "rev-parse", "HEAD")
    _git(repository, "merge", "--quiet", "--no-ff", "feature", "-m", "merge")
    merge = _git(repository, "rev-parse", "HEAD")
    assert _git(repository, "show", "-s", "--format=%P", merge).split() == [previous, head]
    return repository, previous, head, merge


def _bundle(previous: str, head: str, merge: str) -> dict[str, Any]:
    return {
        "assignment": {"assignment_id": "assignment-1"},
        "task": {
            "organization_id": "org-1",
            "repository_id": "example-consumer-pilot",
            "task_id": "task-1",
        },
        "checkout": {
            "target_branch": "main",
            "base_sha": previous,
            "head_sha": head,
            "target_sha": merge,
        },
        "diff": {"changed_paths": ["src/example.py"]},
        "policy": {"version": "1"},
        "workflow": {
            "purpose": "rollback",
            "merge": {
                "merge_id": "merge-1",
                "previous_target_sha": previous,
                "head_sha": head,
                "merge_commit_sha": merge,
            },
        },
    }


def test_git_rollback_is_exact_deterministic_and_published(tmp_path: Path) -> None:
    repository, previous, head, merge = _repository(tmp_path)
    published: list[tuple[str, str, str]] = []

    def publish(*, repository: Path, assignment_id: str, commit_sha: str) -> str:
        metadata = subprocess.run(
            ["git", "-C", str(repository), "show", "-s", "--format=%H%n%P%n%T", commit_sha],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        published.append((metadata[0], metadata[1], metadata[2]))
        return f"refs/heads/agentic-revert/{assignment_id}"

    executor = GitRollbackExecutor(repository, publish)
    assignment = {"assignment_id": "assignment-1", "purpose": "rollback"}
    bundle = _bundle(previous, head, merge)

    first = executor.execute(
        assignment=assignment,
        input_bundle=bundle,
        reason="Required CI failed after merge",
    )
    second = executor.execute(
        assignment=assignment,
        input_bundle=bundle,
        reason="Required CI failed after merge",
    )

    assert first == second
    assert first.base_sha == first.target_sha == merge
    assert first.paths == ("src/example.py",)
    assert first.published_ref == "refs/heads/agentic-revert/assignment-1"
    assert published[0][0] == first.head_sha
    assert published[0][1] == merge
    assert published[0][2] == published[1][2]
    assert first.verification_evidence["results"]["deterministic_commit"] is True
    json.dumps(first.verification_evidence, allow_nan=False)


def test_git_rollback_rejects_path_understatement_before_publish(tmp_path: Path) -> None:
    repository, previous, head, merge = _repository(tmp_path)
    called = False

    def publish(**_: Any) -> str:
        nonlocal called
        called = True
        return "refs/heads/agentic-revert/assignment-1"

    bundle = _bundle(previous, head, merge)
    bundle["diff"]["changed_paths"] = ["README.md"]
    with pytest.raises(RollbackError) as raised:
        GitRollbackExecutor(repository, publish).execute(
            assignment={"assignment_id": "assignment-1", "purpose": "rollback"},
            input_bundle=bundle,
            reason="Rollback exact merge",
        )
    assert raised.value.code == "rollback_path_mismatch"
    assert called is False


def test_https_publisher_uses_only_exact_bounded_ref(tmp_path: Path) -> None:
    calls: list[tuple[list[str], Mapping[str, Any]]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "ok\n", "")

    publisher = HTTPSRollbackPublisher("https://github.com/TobiasEdman/example-consumer.git", run=run)
    target = publisher(
        repository=tmp_path,
        assignment_id="assignment-1",
        commit_sha="a" * 40,
    )

    assert target == "refs/heads/agentic-revert/assignment-1"
    command, kwargs = calls[0]
    assert "protocol.https.allow=always" in command
    assert "http.followRedirects=false" in command
    assert "http.sslVerify=true" in command
    assert command[-1] == "a" * 40 + ":refs/heads/agentic-revert/assignment-1"
    assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"

    with pytest.raises(RollbackError, match="binding"):
        publisher(repository=tmp_path, assignment_id="../../main", commit_sha="a" * 40)
    with pytest.raises(ValueError, match="exact HTTPS"):
        HTTPSRollbackPublisher("https://token@github.com/example/repo.git")
    with pytest.raises(ValueError, match="unsafe override"):
        HTTPSRollbackPublisher(
            "https://github.com/example/repo.git",
            environment={"GIT_CONFIG_COUNT": "1"},
        )
    with pytest.raises(ValueError, match="fail-closed force"):
        HTTPSRollbackPublisher(
            "https://github.com/example/repo.git",
            environment={"GIT_ASKPASS": "/usr/local/bin/agentic-askpass"},
        )
