"""Isolated execution of untrusted submission verification."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
import tarfile
import tempfile
import threading
from typing import Callable, Sequence
from uuid import uuid4


Run = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class RunnerResult:
    passed: bool
    exit_code: int
    output: str
    timed_out: bool = False
    output_sha256: str = ""
    commit_sha: str | None = None


_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_IMAGE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}\Z")
_HOST_ENVIRONMENT = {"PATH": "/usr/local/bin:/usr/bin:/bin"}
_MAX_ARCHIVE_MEMBERS = 20_000
_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
_MAX_LOG_BYTES = 20_000


class IsolatedRunner:
    def __init__(
        self,
        image: str,
        *,
        run: Run = subprocess.run,
        memory: str = "2g",
        cpus: str = "2",
        pids_limit: int = 256,
    ) -> None:
        if not _IMAGE.fullmatch(image):
            raise ValueError("review image must be pinned by sha256 digest")
        self.image = image
        self._run = run
        self.memory = memory
        self.cpus = cpus
        self.pids_limit = pids_limit

    def command(
        self,
        checkout: Path,
        verification: Sequence[str],
        *,
        container_name: str | None = None,
    ) -> list[str]:
        if not checkout.is_absolute():
            raise ValueError("checkout path must be absolute")
        if not verification:
            raise ValueError("verification command is required")
        script = "cp -R /submission/. /work/ && cd /work && exec " + _shell_join(verification)
        return [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name or f"agentic-verify-{uuid4()}",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--pids-limit",
            str(self.pids_limit),
            "--memory",
            self.memory,
            "--cpus",
            self.cpus,
            "--user",
            "65534:65534",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=256m",
            "--tmpfs",
            "/work:rw,exec,nosuid,nodev,size=2g",
            "--mount",
            f"type=bind,src={checkout},dst=/submission,readonly",
            "--env",
            "HOME=/tmp",
            "--env",
            "CI=true",
            "--workdir",
            "/work",
            "--entrypoint",
            "/bin/sh",
            self.image,
            "-ceu",
            script,
        ]

    def _verify_materialized(
        self, checkout: Path, verification: Sequence[str], *, timeout_seconds: int = 900
    ) -> RunnerResult:
        container_name = f"agentic-verify-{uuid4()}"
        command = self.command(checkout, verification, container_name=container_name)
        # Test doubles may inject a completed-process runner; production always
        # takes the streaming Popen path below.
        if self._run is not subprocess.run:
            return self._verify_with_injected_run(
                command, container_name=container_name, timeout_seconds=timeout_seconds
            )
        hasher = hashlib.sha256()
        tail = bytearray()
        reader_error: list[BaseException] = []
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=_HOST_ENVIRONMENT,
        )

        def drain() -> None:
            try:
                assert process.stdout is not None
                while chunk := process.stdout.read(65_536):
                    hasher.update(chunk)
                    tail.extend(chunk)
                    if len(tail) > _MAX_LOG_BYTES:
                        del tail[: len(tail) - _MAX_LOG_BYTES]
            except BaseException as exc:  # pragma: no cover - defensive OS boundary
                reader_error.append(exc)

        reader = threading.Thread(target=drain, name=f"log-{container_name}", daemon=True)
        reader.start()
        timed_out = False
        try:
            exit_code = process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            process.wait(timeout=10)
            exit_code = 124
        finally:
            self._remove_container(container_name)
            reader.join(timeout=10)
        if reader.is_alive() or reader_error:
            raise RuntimeError("isolated verification output could not be bounded")
        output = tail.decode("utf-8", errors="replace")
        return RunnerResult(
            not timed_out and exit_code == 0,
            exit_code,
            output,
            timed_out=timed_out,
            output_sha256=hasher.hexdigest(),
        )

    def _verify_with_injected_run(
        self, command: list[str], *, container_name: str, timeout_seconds: int
    ) -> RunnerResult:
        try:
            completed = self._run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
                env=_HOST_ENVIRONMENT,
            )
        except subprocess.TimeoutExpired as exc:
            output = "".join(part for part in (exc.stdout, exc.stderr) if isinstance(part, str))
            return RunnerResult(
                False,
                124,
                output[-_MAX_LOG_BYTES:],
                timed_out=True,
                output_sha256=hashlib.sha256(output.encode()).hexdigest(),
            )
        output = completed.stdout + completed.stderr
        return RunnerResult(
            completed.returncode == 0,
            completed.returncode,
            output[-_MAX_LOG_BYTES:],
            output_sha256=hashlib.sha256(output.encode()).hexdigest(),
        )

    def _remove_container(self, container_name: str) -> None:
        subprocess.run(
            ["docker", "rm", "--force", container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=30,
            env=_HOST_ENVIRONMENT,
        )

    def verify_commit(
        self,
        repository: Path,
        commit_sha: str,
        verification: Sequence[str],
        *,
        timeout_seconds: int = 900,
    ) -> RunnerResult:
        """Verify an exact tracked Git tree, never a mutable working directory."""

        repository = repository.resolve()
        normalized_sha = commit_sha.lower()
        if not repository.is_dir() or not _FULL_SHA.fullmatch(normalized_sha):
            raise ValueError("repository and full commit SHA are required")
        resolved = subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{normalized_sha}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            check=False,
            env=_HOST_ENVIRONMENT,
        )
        if resolved.returncode != 0 or resolved.stdout.strip().lower() != normalized_sha:
            raise ValueError("commit SHA is not an exact commit in the repository")

        with tempfile.TemporaryDirectory(prefix="agentic-immutable-") as temporary:
            root = Path(temporary)
            archive_path = root / "submission.tar"
            checkout = root / "submission"
            archived = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repository),
                    "archive",
                    "--format=tar",
                    f"--output={archive_path}",
                    normalized_sha,
                ],
                capture_output=True,
                text=True,
                check=False,
                env=_HOST_ENVIRONMENT,
            )
            if archived.returncode != 0:
                raise RuntimeError("exact commit archive could not be materialized")
            checkout.mkdir(mode=0o755)
            _extract_git_archive(archive_path, checkout)
            _make_read_only_tree(checkout)
            result = self._verify_materialized(
                checkout, verification, timeout_seconds=timeout_seconds
            )
            return RunnerResult(
                passed=result.passed,
                exit_code=result.exit_code,
                output=result.output,
                timed_out=result.timed_out,
                output_sha256=result.output_sha256,
                commit_sha=normalized_sha,
            )


def _extract_git_archive(archive_path: Path, destination: Path) -> None:
    """Extract only bounded regular files/directories from a Git-owned tar."""

    total_size = 0
    with tarfile.open(archive_path, mode="r:") as archive:
        members = archive.getmembers()
        if len(members) > _MAX_ARCHIVE_MEMBERS:
            raise RuntimeError("exact commit archive has too many entries")
        for member in members:
            path = Path(member.name)
            if (
                path.is_absolute()
                or not path.parts
                or any(part in {"", ".", ".."} for part in path.parts)
                or member.issym()
                or member.islnk()
                or not (member.isdir() or member.isfile())
            ):
                raise RuntimeError("exact commit archive contains an unsafe entry")
            total_size += member.size
            if total_size > _MAX_ARCHIVE_BYTES:
                raise RuntimeError("exact commit archive exceeds the size limit")
            target = destination.joinpath(*path.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
                continue
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            source = archive.extractfile(member)
            if source is None:
                raise RuntimeError("exact commit archive file is unreadable")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
            descriptor = os.open(target, flags, 0o700 if member.mode & 0o111 else 0o600)
            with os.fdopen(descriptor, "wb") as output:
                shutil.copyfileobj(source, output)


def _make_read_only_tree(root: Path) -> None:
    """Let the container's unprivileged UID read, but never write, the tree."""

    for directory, directories, files in os.walk(root, topdown=False):
        for name in files:
            path = Path(directory) / name
            executable = bool(path.stat().st_mode & 0o111)
            path.chmod(0o555 if executable else 0o444)
        for name in directories:
            (Path(directory) / name).chmod(0o555)
    root.chmod(0o555)


def _shell_join(values: Sequence[str]) -> str:
    """Quote argv for the shell *inside* the untrusted container."""
    return " ".join("'" + value.replace("'", "'\"'\"'") + "'" for value in values)
