"""Isolated execution of untrusted submission verification."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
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
    tree_sha256: str = ""


_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_IMAGE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}\Z")
_HOST_ENVIRONMENT = {"PATH": "/usr/local/bin:/usr/bin:/bin"}
_MAX_TREE_MEMBERS = 20_000
_MAX_TREE_BYTES = 512 * 1024 * 1024
_MAX_LOG_BYTES = 20_000
_MAX_GIT_OUTPUT_BYTES = 8 * 1024 * 1024
_GIT_ENVIRONMENT = {
    **_HOST_ENVIRONMENT,
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_GRAFT_FILE": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "LC_ALL": "C",
}
_GIT_CONFIG = (
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "protocol.ext.allow=never",
    "-c",
    "protocol.file.allow=never",
)


def _require_resolved_executable(path: Path, label: str) -> None:
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"{label} must be an absolute resolved executable") from exc
    if (
        not path.is_absolute()
        or resolved != path
        or not path.is_file()
        or not os.access(path, os.X_OK)
    ):
        raise ValueError(f"{label} must be an absolute resolved executable")


class IsolatedRunner:
    def __init__(
        self,
        image: str,
        *,
        git: Path,
        docker: Path,
        run: Run = subprocess.run,
        memory: str = "2g",
        cpus: str = "2",
        pids_limit: int = 256,
    ) -> None:
        if not _IMAGE.fullmatch(image):
            raise ValueError("review image must be pinned by sha256 digest")
        _require_resolved_executable(git, "review Git")
        _require_resolved_executable(docker, "review Docker")
        self.image = image
        self.git = git
        self.docker = docker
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
            os.fspath(self.docker),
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
            [os.fspath(self.docker), "rm", "--force", container_name],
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
        resolved = _run_git_bounded(
            [
                str(self.git),
                *_GIT_CONFIG,
                "-C",
                str(repository),
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{normalized_sha}^{{commit}}",
            ],
            maximum=4096,
        )
        try:
            resolved_commit = resolved.stdout.decode("ascii", "strict").strip().lower()
        except UnicodeError as exc:
            raise ValueError("commit SHA is not an exact commit in the repository") from exc
        if resolved.returncode != 0 or resolved_commit != normalized_sha:
            raise ValueError("commit SHA is not an exact commit in the repository")

        with tempfile.TemporaryDirectory(prefix="agentic-immutable-") as temporary:
            root = Path(temporary)
            checkout = root / "submission"
            checkout.mkdir(mode=0o755)
            tree_sha256 = _materialize_raw_git_tree(
                self.git, repository, normalized_sha, checkout
            )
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
                tree_sha256=tree_sha256,
            )


def _git_command(git: Path, repository: Path, *arguments: str) -> list[str]:
    return [
        str(git),
        *_GIT_CONFIG,
        "-C",
        str(repository),
        *arguments,
    ]


def _run_git_bounded(
    command: list[str], *, maximum: int = _MAX_GIT_OUTPUT_BYTES, timeout: int = 30
) -> subprocess.CompletedProcess[bytes]:
    """Run reviewed Git without allowing pipes or captured output to grow unbounded."""
    if maximum < 1:
        raise RuntimeError("exact Git output limit is invalid")
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_GIT_ENVIRONMENT,
    )
    buffers = (bytearray(), bytearray())
    exceeded = threading.Event()
    reader_errors: list[BaseException] = []

    def drain(stream: object, buffer: bytearray) -> None:
        try:
            while chunk := stream.read(65_536):  # type: ignore[attr-defined]
                if len(buffer) + len(chunk) > maximum:
                    exceeded.set()
                    try:
                        process.kill()
                    except OSError:
                        pass
                    continue
                if not exceeded.is_set():
                    buffer.extend(chunk)
        except BaseException as exc:  # pragma: no cover - defensive OS boundary
            reader_errors.append(exc)

    assert process.stdout is not None and process.stderr is not None
    readers = (
        threading.Thread(target=drain, args=(process.stdout, buffers[0]), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, buffers[1]), daemon=True),
    )
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        returncode = process.wait()
    finally:
        for reader in readers:
            reader.join(timeout=5)
    if any(reader.is_alive() for reader in readers) or reader_errors:
        raise RuntimeError("exact Git command output failed")
    if exceeded.is_set():
        raise RuntimeError("exact Git command exceeded its output limit")
    if timed_out:
        raise RuntimeError("exact Git command timed out")
    return subprocess.CompletedProcess(
        command, returncode, bytes(buffers[0]), bytes(buffers[1])
    )


def _raw_tree_entries(
    git: Path, repository: Path, commit_sha: str
) -> list[tuple[str, str, str]]:
    result = _run_git_bounded(
        _git_command(git, repository, "ls-tree", "-r", "-z", "--full-tree", commit_sha),
    )
    if result.returncode != 0:
        raise RuntimeError("exact commit tree could not be enumerated")
    raw_entries = [entry for entry in result.stdout.split(b"\0") if entry]
    if len(raw_entries) > _MAX_TREE_MEMBERS:
        raise RuntimeError("exact commit tree has too many entries")
    entries: list[tuple[str, str, str]] = []
    observed: set[str] = set()
    for raw_entry in raw_entries:
        metadata, separator, raw_path = raw_entry.partition(b"\t")
        parts = metadata.split(b" ")
        if not separator or len(parts) != 3:
            raise RuntimeError("exact commit tree contains an unsafe entry")
        try:
            mode, object_type, object_id = (value.decode("ascii") for value in parts)
            path = raw_path.decode("utf-8", "strict")
        except UnicodeError as exc:
            raise RuntimeError("exact commit tree contains an unsafe entry") from exc
        relative = Path(path)
        if (
            mode not in {"100644", "100755"}
            or object_type != "blob"
            or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", object_id) is None
            or relative.is_absolute()
            or not relative.parts
            or any(part in {"", ".", ".."} for part in relative.parts)
            or "\\" in path
            or any(ord(character) < 32 or ord(character) == 127 for character in path)
            or path in observed
        ):
            raise RuntimeError("exact commit tree contains an unsafe entry")
        observed.add(path)
        entries.append((mode, object_id, path))
    return entries


def _write_raw_blob(
    git: Path,
    repository: Path,
    object_id: str,
    target: Path,
    *,
    executable: bool,
    remaining: int,
) -> tuple[int, str]:
    size_result = _run_git_bounded(
        _git_command(git, repository, "cat-file", "-s", object_id),
        maximum=128,
    )
    try:
        expected_size = int(size_result.stdout.decode("ascii", "strict").strip())
    except (UnicodeError, ValueError) as exc:
        raise RuntimeError("exact commit blob size is invalid") from exc
    if (
        size_result.returncode != 0
        or expected_size < 0
        or expected_size > remaining
    ):
        raise RuntimeError("exact commit tree exceeds the size limit")
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(target, flags, 0o700 if executable else 0o600)
    size = 0
    digest = hashlib.sha256()
    object_digest = hashlib.sha1() if len(object_id) == 40 else hashlib.sha256()
    object_digest.update(f"blob {expected_size}\0".encode())
    try:
        process = subprocess.Popen(
            _git_command(git, repository, "cat-file", "blob", object_id),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_GIT_ENVIRONMENT,
        )
        exceeded = threading.Event()
        reader_errors: list[BaseException] = []

        def copy_blob() -> None:
            nonlocal size
            try:
                assert process.stdout is not None
                while chunk := process.stdout.read(65_536):
                    if size + len(chunk) > expected_size or size + len(chunk) > remaining:
                        exceeded.set()
                        try:
                            process.kill()
                        except OSError:
                            pass
                        continue
                    view = memoryview(chunk)
                    while view:
                        written = os.write(descriptor, view)
                        if written <= 0:
                            raise RuntimeError("exact commit blob could not be materialized")
                        view = view[written:]
                    size += len(chunk)
                    digest.update(chunk)
                    object_digest.update(chunk)
            except BaseException as exc:  # pragma: no cover - defensive OS boundary
                reader_errors.append(exc)
                try:
                    process.kill()
                except OSError:
                    pass

        def drain_errors() -> None:
            total = 0
            try:
                assert process.stderr is not None
                while chunk := process.stderr.read(65_536):
                    total += len(chunk)
                    if total > _MAX_GIT_OUTPUT_BYTES:
                        exceeded.set()
                        try:
                            process.kill()
                        except OSError:
                            pass
            except BaseException as exc:  # pragma: no cover - defensive OS boundary
                reader_errors.append(exc)

        readers = (
            threading.Thread(target=copy_blob, daemon=True),
            threading.Thread(target=drain_errors, daemon=True),
        )
        for reader in readers:
            reader.start()
        timed_out = False
        try:
            returncode = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            returncode = process.wait()
        finally:
            for reader in readers:
                reader.join(timeout=5)
        if any(reader.is_alive() for reader in readers) or reader_errors:
            raise RuntimeError("exact commit blob output failed")
        if timed_out:
            raise RuntimeError("exact commit blob materialization timed out")
        if exceeded.is_set():
            raise RuntimeError("exact commit blob exceeded its output limit")
        if returncode != 0 or size != expected_size or object_digest.hexdigest() != object_id:
            raise RuntimeError("exact commit blob could not be materialized")
        os.fsync(descriptor)
    except BaseException:
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(descriptor)
    return size, digest.hexdigest()


def _materialize_raw_git_tree(
    git: Path, repository: Path, commit_sha: str, destination: Path
) -> str:
    """Materialize raw 100644/100755 Git blobs, ignoring attributes and filters."""

    entries = _raw_tree_entries(git, repository, commit_sha)
    total = 0
    inventory: dict[str, dict[str, str]] = {}
    for mode, object_id, path in entries:
        target = destination.joinpath(*Path(path).parts)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        size, digest = _write_raw_blob(
            git,
            repository,
            object_id,
            target,
            executable=mode == "100755",
            remaining=_MAX_TREE_BYTES - total,
        )
        total += size
        inventory[path] = {"mode": mode, "sha256": digest}
    if entries != _raw_tree_entries(git, repository, commit_sha):
        raise RuntimeError("exact commit tree changed while materializing")
    serialized = "\n".join(
        f"{path}\0{value['mode']}\0{value['sha256']}"
        for path, value in sorted(inventory.items())
    ).encode()
    return hashlib.sha256(serialized).hexdigest()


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
