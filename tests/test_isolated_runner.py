from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agentic_task.isolated_runner import IsolatedRunner


IMAGE = "python@sha256:" + "a" * 64


def _repository(path: Path) -> tuple[Path, str]:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.invalid"], check=True
    )
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "tracked.txt").write_text("tracked\n")
    subprocess.run(["git", "-C", str(path), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "fixture"], check=True)
    sha = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return path, sha


def test_image_must_be_content_pinned() -> None:
    with pytest.raises(ValueError):
        IsolatedRunner("python:3.12")


def test_command_has_no_network_secrets_capabilities_or_host_writes(tmp_path: Path) -> None:
    command = IsolatedRunner(IMAGE).command(tmp_path, ["python", "-m", "pytest"])
    joined = " ".join(command)
    assert "--network none" in joined
    assert "--read-only" in command
    assert "--entrypoint" in command
    assert command[command.index("--entrypoint") + 1] == "/bin/sh"
    assert "--name" in command
    assert "--cap-drop ALL" in joined
    assert "no-new-privileges:true" in command
    assert any(f"src={tmp_path},dst=/submission,readonly" in value for value in command)
    assert "--pids-limit 256" in joined
    assert "--memory 2g" in joined
    assert "--cpus 2" in joined
    assert not any("TOKEN" in value or "KEY" in value for value in command)


def test_host_subprocess_receives_no_inherited_environment(tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []
    materialized: dict[str, object] = {}

    def fake(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        mount = next(value for value in command if "dst=/submission,readonly" in value)
        checkout = Path(mount.split("src=", 1)[1].split(",dst=", 1)[0])
        materialized.update(
            {
                "tracked": (checkout / "tracked.txt").read_text(),
                "git": (checkout / ".git").exists(),
                "untracked": (checkout / "untracked-secret").exists(),
                "root_mode": checkout.stat().st_mode & 0o777,
                "file_mode": (checkout / "tracked.txt").stat().st_mode & 0o777,
            }
        )
        return subprocess.CompletedProcess(command, 0, "ok", "")

    repository, sha = _repository(tmp_path)
    (repository / "untracked-secret").write_text("must-not-be-mounted\n")
    result = IsolatedRunner(IMAGE, run=fake).verify_commit(repository, sha, ["pytest", "-q"])
    assert result.passed
    assert result.commit_sha == sha
    assert len(result.output_sha256) == 64
    assert calls[0][1]["env"] == {"PATH": "/usr/local/bin:/usr/bin:/bin"}
    assert materialized == {
        "tracked": "tracked\n",
        "git": False,
        "untracked": False,
        "root_mode": 0o555,
        "file_mode": 0o444,
    }


def test_timeout_fails_closed(tmp_path: Path) -> None:
    def timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("docker", 1, output="partial")

    repository, sha = _repository(tmp_path)
    result = IsolatedRunner(IMAGE, run=timeout).verify_commit(
        repository, sha, ["pytest"], timeout_seconds=1
    )
    assert not result.passed
    assert result.timed_out
    assert result.exit_code == 124
    assert result.commit_sha == sha


def test_verify_commit_rejects_mutable_ref_and_symlink_tree(tmp_path: Path) -> None:
    repository, sha = _repository(tmp_path)
    runner = IsolatedRunner(IMAGE, run=lambda *_args, **_kwargs: None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="full commit SHA"):
        runner.verify_commit(repository, "HEAD", ["pytest"])

    (repository / "unsafe-link").symlink_to("/etc/passwd")
    subprocess.run(["git", "-C", str(repository), "add", "unsafe-link"], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-qm", "link"], check=True)
    link_sha = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    with pytest.raises(RuntimeError, match="unsafe entry"):
        runner.verify_commit(repository, link_sha, ["pytest"])
