#!/usr/bin/env python3
"""Verify the exact non-gating review resource set; never run a reviewer."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path, PurePosixPath


REQUIRED = {
    ".agents/prompts/docs-reviewer.md",
    ".agents/prompts/pragmatic-reviewer.md",
    ".agents/prompts/reviewer-system-contract.md",
    ".agents/prompts/security-reviewer.md",
}
SHA256 = re.compile(r"[0-9a-f]{64}")
MANIFEST_SHA256 = "cc4fc27252530407127d32fa71f8521cfaf6ffb6c6ef0bcaec0aa55dc2ce0482"


def read_regular(root: Path, relative: str) -> bytes:
    path = PurePosixPath(relative)
    if path.is_absolute() or not path.parts or str(path) != relative or ".." in path.parts:
        raise ValueError(f"unsafe review resource path: {relative}")
    current = root
    for component in path.parts[:-1]:
        current = current / component
        marker = current.lstat()
        if stat.S_ISLNK(marker.st_mode) or not stat.S_ISDIR(marker.st_mode):
            raise ValueError(f"unsafe review resource parent: {relative}")
    target = root / relative
    before = target.lstat()
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    if not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("platform lacks no-follow file support")
    descriptor = os.open(target, flags | os.O_NOFOLLOW)
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or (before.st_dev, before.st_ino, before.st_size)
            != (opened.st_dev, opened.st_ino, opened.st_size)
        ):
            raise ValueError(f"unsafe review resource: {relative}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(descriptor)
        if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ValueError(f"review resource changed while read: {relative}")
    finally:
        os.close(descriptor)
    return b"".join(chunks)


def verify(root: Path, manifest_path: Path) -> None:
    manifest_relative = manifest_path.relative_to(root).as_posix()
    manifest_bytes = read_regular(root, manifest_relative)
    if hashlib.sha256(manifest_bytes).hexdigest() != MANIFEST_SHA256:
        raise ValueError("review resource manifest digest mismatch")
    manifest = json.loads(manifest_bytes)
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"schema_version", "purpose", "files"}
        or manifest.get("schema_version") != "1"
        or manifest.get("purpose") != "non-gating-review-resource-validation"
        or not isinstance(manifest.get("files"), dict)
        or set(manifest["files"]) != REQUIRED
    ):
        raise ValueError("review resource manifest has an invalid shape")
    for relative, expected in sorted(manifest["files"].items()):
        if not isinstance(expected, str) or SHA256.fullmatch(expected) is None:
            raise ValueError(f"invalid review resource digest: {relative}")
        actual = hashlib.sha256(read_regular(root, relative)).hexdigest()
        if actual != expected:
            raise ValueError(f"review resource digest mismatch: {relative}")


def main() -> int:
    root = Path.cwd().resolve(strict=True)
    manifest = root / ".agents" / "review-resources.json"
    try:
        verify(root, manifest)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        print(f"review resource validation failed: {exc}", file=sys.stderr)
        return 1
    print("non-gating review resources verified; no reviewer ran")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
