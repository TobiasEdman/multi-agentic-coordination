from __future__ import annotations

import hashlib
import io
import os
import subprocess
from pathlib import Path

import pytest

import agentic_task.isolated_runner as isolated
from agentic_task.isolated_runner import IsolatedRunner


IMAGE = "python@sha256:" + "a" * 64
GIT = Path("/usr/bin/git")
DOCKER = Path("/usr/bin/true").resolve(strict=True)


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
        IsolatedRunner("python:3.12", git=GIT, docker=DOCKER)


def test_git_and_docker_must_be_explicit_resolved_executables(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="review Docker"):
        IsolatedRunner(IMAGE, git=GIT, docker=Path("docker"))
    link = tmp_path / "docker"
    link.symlink_to(DOCKER)
    with pytest.raises(ValueError, match="review Docker"):
        IsolatedRunner(IMAGE, git=GIT, docker=link)


def test_command_has_no_network_secrets_capabilities_or_host_writes(tmp_path: Path) -> None:
    command = IsolatedRunner(IMAGE, git=GIT, docker=DOCKER).command(
        tmp_path, ["python", "-m", "pytest"]
    )
    assert command[0] == os.fspath(DOCKER)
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
    result = IsolatedRunner(IMAGE, git=GIT, docker=DOCKER, run=fake).verify_commit(
        repository, sha, ["pytest", "-q"]
    )
    assert result.passed
    assert result.commit_sha == sha
    assert len(result.tree_sha256) == 64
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
    result = IsolatedRunner(IMAGE, git=GIT, docker=DOCKER, run=timeout).verify_commit(
        repository, sha, ["pytest"], timeout_seconds=1
    )
    assert not result.passed
    assert result.timed_out
    assert result.exit_code == 124
    assert result.commit_sha == sha


def test_verify_commit_rejects_mutable_ref_and_symlink_tree(tmp_path: Path) -> None:
    repository, sha = _repository(tmp_path)
    runner = IsolatedRunner(
        IMAGE, git=GIT, docker=DOCKER, run=lambda *_args, **_kwargs: None
    )  # type: ignore[arg-type]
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


def test_raw_tree_ignores_export_substitution_filters_and_eol(tmp_path: Path) -> None:
    repository, _sha = _repository(tmp_path)
    (repository / ".gitattributes").write_text(
        "raw.txt export-subst filter=hostile text eol=lf working-tree-encoding=UTF-8\n"
        "tracked.txt export-ignore\n"
    )
    (repository / "raw.txt").write_text("$Format:%H$\n")
    executable = repository / "run.sh"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    subprocess.run(["git", "-C", str(repository), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-qm", "attributes"], check=True)
    sha = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    observed: dict[str, object] = {}

    def fake(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        mount = next(value for value in command if "dst=/submission,readonly" in value)
        checkout = Path(mount.split("src=", 1)[1].split(",dst=", 1)[0])
        observed["raw"] = (checkout / "raw.txt").read_bytes()
        observed["ignored"] = (checkout / "tracked.txt").read_text()
        observed["attributes"] = (checkout / ".gitattributes").is_file()
        observed["executable_mode"] = (checkout / "run.sh").stat().st_mode & 0o777
        return subprocess.CompletedProcess(command, 0, "ok", "")

    result = IsolatedRunner(IMAGE, git=GIT, docker=DOCKER, run=fake).verify_commit(
        repository, sha, ["pytest"]
    )
    assert result.passed
    assert observed == {
        "raw": b"$Format:%H$\n",
        "ignored": "tracked\n",
        "attributes": True,
        "executable_mode": 0o555,
    }


def test_raw_tree_ignores_replace_refs_and_preserves_executable_mode(tmp_path: Path) -> None:
    repository, original = _repository(tmp_path)
    (repository / "tracked.txt").write_text("replacement\n")
    script = repository / "run.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    subprocess.run(["git", "-C", str(repository), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-qm", "replacement"], check=True)
    replacement = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    subprocess.run(["git", "-C", str(repository), "replace", original, replacement], check=True)
    observed: dict[str, object] = {}

    def fake(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        mount = next(value for value in command if "dst=/submission,readonly" in value)
        checkout = Path(mount.split("src=", 1)[1].split(",dst=", 1)[0])
        observed["tracked"] = (checkout / "tracked.txt").read_text()
        observed["script"] = (checkout / "run.sh").exists()
        return subprocess.CompletedProcess(command, 0, "ok", "")

    result = IsolatedRunner(IMAGE, git=GIT, docker=DOCKER, run=fake).verify_commit(
        repository, original, ["pytest"]
    )
    assert result.passed
    assert observed == {"tracked": "tracked\n", "script": False}


def test_raw_tree_rejects_submodule_gitlink_mode(tmp_path: Path) -> None:
    repository, sha = _repository(tmp_path)
    subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{sha},nested",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(repository), "commit", "-qm", "gitlink"], check=True)
    gitlink_sha = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    runner = IsolatedRunner(
        IMAGE, git=GIT, docker=DOCKER, run=lambda *_args, **_kwargs: None
    )  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="unsafe entry"):
        runner.verify_commit(repository, gitlink_sha, ["pytest"])


def test_raw_tree_rejects_duplicate_traversal_and_member_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, sha = _repository(tmp_path)

    def completed(stdout: bytes) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 0, stdout, b"")

    monkeypatch.setattr(
        isolated,
        "_run_git_bounded",
        lambda *_args, **_kwargs: completed(
            f"100644 blob {'a' * 40}\t../escape\0".encode()
        ),
    )
    with pytest.raises(RuntimeError, match="unsafe entry"):
        isolated._raw_tree_entries(GIT, repository, sha)

    monkeypatch.setattr(
        isolated,
        "_run_git_bounded",
        lambda *_args, **_kwargs: completed(
            f"100644 blob {'a' * 40}\tcontrol\nname\0".encode()
        ),
    )
    with pytest.raises(RuntimeError, match="unsafe entry"):
        isolated._raw_tree_entries(GIT, repository, sha)

    monkeypatch.setattr(isolated, "_MAX_TREE_MEMBERS", 1)
    monkeypatch.setattr(
        isolated,
        "_run_git_bounded",
        lambda *_args, **_kwargs: completed(
            (
                f"100644 blob {'a' * 40}\ta\0"
                f"100644 blob {'b' * 40}\tb\0"
            ).encode()
        ),
    )
    with pytest.raises(RuntimeError, match="too many entries"):
        isolated._raw_tree_entries(GIT, repository, sha)


def test_raw_tree_detects_tree_race_and_byte_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, sha = _repository(tmp_path)
    destination = tmp_path / "materialized"
    destination.mkdir()
    sequences = [
        [("100644", "a" * 40, "tracked.txt")],
        [("100644", "b" * 40, "tracked.txt")],
    ]
    monkeypatch.setattr(isolated, "_raw_tree_entries", lambda *_args: sequences.pop(0))

    def write_blob(
        _git: Path,
        _repo: Path,
        _object: str,
        target: Path,
        **_kwargs: object,
    ) -> tuple[int, str]:
        target.write_bytes(b"x")
        return 1, hashlib.sha256(b"x").hexdigest()

    monkeypatch.setattr(isolated, "_write_raw_blob", write_blob)
    with pytest.raises(RuntimeError, match="tree changed"):
        isolated._materialize_raw_git_tree(GIT, repository, sha, destination)

    monkeypatch.undo()
    bounded = tmp_path / "bounded"
    bounded.mkdir()
    monkeypatch.setattr(isolated, "_MAX_TREE_BYTES", 1)
    with pytest.raises(RuntimeError, match="size limit"):
        isolated._materialize_raw_git_tree(GIT, repository, sha, bounded)
    assert not (bounded / "tracked.txt").exists()


def test_raw_blob_cat_file_error_removes_partial_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailedProcess:
        def __init__(self) -> None:
            self.stdout = io.BytesIO(b"partial")
            self.stderr = io.BytesIO(b"error")
            self.returncode = 1

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, timeout: int | None = None) -> int:
            del timeout
            return self.returncode

    monkeypatch.setattr(isolated.subprocess, "Popen", lambda *_args, **_kwargs: FailedProcess())
    monkeypatch.setattr(
        isolated,
        "_run_git_bounded",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, b"7\n", b""),
    )
    target = tmp_path / "partial"
    with pytest.raises(RuntimeError, match="could not be materialized"):
        isolated._write_raw_blob(
            GIT,
            tmp_path,
            "a" * 40,
            target,
            executable=False,
            remaining=100,
        )
    assert not target.exists()


def test_raw_git_processes_have_time_and_output_bounds() -> None:
    with pytest.raises(RuntimeError, match="timed out"):
        isolated._run_git_bounded(
            ["/bin/sh", "-c", "sleep 1"], maximum=10, timeout=0.01
        )
    with pytest.raises(RuntimeError, match="output limit"):
        isolated._run_git_bounded(
            ["/usr/bin/printf", "12345678901"], maximum=10, timeout=1
        )
    with pytest.raises(RuntimeError, match="output limit"):
        isolated._run_git_bounded(
            ["/usr/bin/yes"], maximum=4096, timeout=2
        )
