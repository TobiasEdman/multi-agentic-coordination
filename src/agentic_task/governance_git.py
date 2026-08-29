"""One fail-closed Git read boundary for governance service clients."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading
from typing import Any, Mapping

from agentic_task.verified_context import require_verified_repo


MAX_GIT_OUTPUT_BYTES = 4 * 1_048_576


def _git_executable() -> str:
    value = os.environ.get("AGENTIC_GIT_EXECUTABLE", "/usr/bin/git")
    if not Path(value).is_absolute():
        raise RuntimeError("governance Git executable must be absolute")
    return value


def _environment(git: str) -> dict[str, str]:
    return {
        "PATH": f"{Path(git).parent}:/usr/bin:/bin",
        "HOME": "/nonexistent",
        "XDG_CONFIG_HOME": "/nonexistent",
        "LANG": "C",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_GRAFT_FILE": "/dev/null",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PROTOCOL_FROM_USER": "0",
    }


def run_bounded_process(
    command: list[str],
    *,
    timeout: float,
    environment: Mapping[str, str],
    maximum: int | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Drain both pipes concurrently and kill Git as soon as either cap is hit."""

    output_limit = MAX_GIT_OUTPUT_BYTES if maximum is None else maximum
    if output_limit < 1 or output_limit > 64 * 1_048_576:
        raise ValueError("bounded process output limit is invalid")
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
        start_new_session=True,
    )
    buffers = (bytearray(), bytearray())
    exceeded = threading.Event()
    reader_errors: list[BaseException] = []

    def kill_process_group() -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            try:
                process.kill()
            except OSError:
                pass

    def drain(stream: Any, buffer: bytearray) -> None:
        try:
            while chunk := stream.read(65_536):
                remaining = output_limit - len(buffer)
                if len(chunk) > remaining:
                    if remaining > 0:
                        buffer.extend(chunk[:remaining])
                    exceeded.set()
                    kill_process_group()
                    return
                buffer.extend(chunk)
        except BaseException as exc:  # pragma: no cover - defensive OS boundary
            reader_errors.append(exc)
            kill_process_group()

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
        kill_process_group()
        returncode = process.wait()
    finally:
        for reader in readers:
            reader.join(timeout=5)
        process.stdout.close()
        process.stderr.close()
    if any(reader.is_alive() for reader in readers) or reader_errors:
        raise RuntimeError("governance Git output could not be read safely")
    if exceeded.is_set():
        raise RuntimeError("governance Git output exceeded its bound")
    if timed_out:
        raise RuntimeError("governance Git command timed out")
    return subprocess.CompletedProcess(
        command,
        returncode,
        stdout=bytes(buffers[0]),
        stderr=bytes(buffers[1]),
    )


def run_governance_git(
    repo: Path,
    *arguments: str,
    text: bool = True,
    timeout: float = 30,
) -> subprocess.CompletedProcess[Any]:
    """Run a bounded read-only Git query and recheck every verified binding.

    The second recheck makes repository/Git-dir/config swaps observable before
    any authenticated service mutation can consume the returned metadata.
    """

    repository = require_verified_repo(repo)
    git = _git_executable()
    command = [
        git,
        "--no-replace-objects",
        "-c",
        "protocol.allow=never",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "credential.helper=",
        "-c",
        "core.sshCommand=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.attributesFile=/dev/null",
        "-C",
        str(repository),
        *arguments,
    ]
    try:
        raw_result = run_bounded_process(
            command,
            timeout=timeout,
            environment=_environment(git),
        )
    finally:
        require_verified_repo(repository)
    if not text:
        return raw_result
    return subprocess.CompletedProcess(
        raw_result.args,
        raw_result.returncode,
        stdout=raw_result.stdout.decode("utf-8", errors="replace"),
        stderr=raw_result.stderr.decode("utf-8", errors="replace"),
    )


__all__ = ["MAX_GIT_OUTPUT_BYTES", "run_bounded_process", "run_governance_git"]
