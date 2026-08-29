"""Single fail-closed inventory of autonomous-governance control paths."""

from __future__ import annotations

import argparse
from pathlib import PurePosixPath
import sys
from typing import Sequence


PROTECTED_CONTROL_PREFIXES = (
    ".agents/",
    ".github/",
    "auth/",
    "crypto/",
    "deploy/",
    "scripts/",
    "secrets/",
    "security/",
    "src/agentic_task/",
)
PROTECTED_CONTROL_FILES = frozenset(
    {"Dockerfile", "Containerfile", "pyproject.toml", "uv.lock"}
)


def normalize_control_path(value: str) -> str | None:
    """Return one canonical repository path, or ``None`` when ambiguous."""

    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if "\\" in value or value.startswith("/") or "\x00" in value:
        return None
    path = PurePosixPath(value)
    if (
        not path.parts
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.as_posix() != value
    ):
        return None
    return value


def is_protected_control_path(value: str) -> bool:
    """Fail closed for malformed paths and every authority/supply-chain path."""

    path = normalize_control_path(value)
    if path is None:
        return True
    if path in PROTECTED_CONTROL_FILES or path.startswith(PROTECTED_CONTROL_PREFIXES):
        return True
    name = path.rsplit("/", 1)[-1]
    return (
        name.startswith("requirements") and name.endswith(".txt")
    ) or name in {"Dockerfile", "Containerfile"}


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--null-input", action="store_true", required=True)
    parser.parse_args(argv)
    raw = sys.stdin.buffer.read()
    try:
        paths = [item.decode("utf-8", "strict") for item in raw.split(b"\0") if item]
    except UnicodeDecodeError:
        print("true")
        return 0
    protected = not paths or any(is_protected_control_path(path) for path in paths)
    print("true" if protected else "false")
    return 0


if __name__ == "__main__":  # pragma: no cover - shell integration owns this path
    raise SystemExit(_main())
