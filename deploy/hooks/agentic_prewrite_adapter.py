#!/usr/bin/env python3
"""Sanitized, fail-closed launcher for the pinned online pre-write hook."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import sys


_PIN_RE = re.compile(r"sha256-([0-9a-f]{64})\Z")
_PASSTHROUGH = frozenset(
    {
        "AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE",
        "AGENTIC_GOVERNANCE_FENCING_TOKEN",
        "AGENTIC_GOVERNANCE_SESSION_ID",
        "AGENTIC_GOVERNANCE_TARGET_BRANCH",
        "AGENTIC_GOVERNANCE_TASK_ID",
        "AGENTIC_GOVERNANCE_TOKEN_FILE",
        "AGENTIC_GOVERNANCE_URL",
    }
)


def _deny(reason: str) -> int:
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"governed write denied: {reason}",
            }
        },
        sys.stdout,
        sort_keys=True,
        separators=(",", ":"),
    )
    sys.stdout.write("\n")
    return 0


def _require_root_owned(path: Path, *, executable: bool = False) -> None:
    metadata = path.lstat()
    if (
        path.is_symlink()
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_mode & 0o022
        or metadata.st_nlink != 1
        or (executable and not metadata.st_mode & stat.S_IXUSR)
    ):
        raise RuntimeError("pinned hook artifact is not administrator controlled")


def _pinned_entrypoint() -> Path:
    adapter = Path(__file__)
    if not adapter.is_absolute():
        raise RuntimeError("hook adapter path is not absolute")
    _require_root_owned(adapter, executable=True)
    binary_directory = adapter.parent
    install_root = binary_directory.parent
    match = _PIN_RE.fullmatch(install_root.name)
    if match is None or install_root.parent != Path("/opt/multi-agentic-governance"):
        raise RuntimeError("hook adapter is outside its content-addressed install root")
    for directory in (binary_directory, install_root, install_root.parent):
        metadata = directory.stat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_mode & 0o022
        ):
            raise RuntimeError("pinned hook install root is not administrator controlled")
    wheel_pin = install_root / "WHEEL.SHA256"
    _require_root_owned(wheel_pin)
    if wheel_pin.read_text(encoding="ascii").strip() != match.group(1):
        raise RuntimeError("pinned hook wheel hash marker differs from its install root")
    entrypoint = binary_directory / "agentic-task"
    _require_root_owned(entrypoint, executable=True)
    return entrypoint


def _sanitized_environment(source: dict[str, str]) -> dict[str, str]:
    environment = {
        "HOME": "/nonexistent",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/bin:/bin",
    }
    for name in _PASSTHROUGH:
        value = source.get(name)
        if value is None:
            continue
        if not value or "\x00" in value or "\r" in value or "\n" in value:
            raise RuntimeError("governance parent context is malformed")
        environment[name] = value
    return environment


def main() -> int:
    try:
        entrypoint = _pinned_entrypoint()
        environment = _sanitized_environment(dict(os.environ))
        os.execve(
            entrypoint,
            [str(entrypoint), "governance", "pre-write-hook"],
            environment,
        )
    except Exception as exc:
        return _deny(type(exc).__name__)


if __name__ == "__main__":
    raise SystemExit(main())
