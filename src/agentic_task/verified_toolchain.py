"""Dispatch coordination commands from an operator-reviewed wheel runtime.

The repository is data, never the trust root.  This file is executed by its
absolute path from a non-editable wheel install under the exact isolated
launcher flags documented in ``.agents/README.md``.  It verifies that external
runtime and a detached repository lock before importing the Typer/jsonschema
command stack.
"""

from __future__ import annotations

import argparse
import base64
import csv
import errno
import hashlib
import importlib
import io
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import threading
import tomllib
import urllib.parse
import zipfile
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from collections.abc import Callable
from importlib import metadata
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple


EMBEDDED_LOCK = "agentic_task/resources/toolchain-lock.json"
# The installer-v4 template predates the rule that a release template may leave
# only detached provenance blank: it also blanks ``tools.docker.sha256`` in every
# runtime profile, so ``_require_release_template`` rejects it. Repositories
# bootstrapped by that installer therefore carry a lock no current release can
# migrate. Bootstrap accepts this one historical byte string exactly, read from
# the authenticated operator package rather than from the repository.
LEGACY_INSTALLER_V4_LOCK = "agentic_task/resources/toolchain-lock-installer-v4.json"
# Immutable detached receipts of authenticated, published previous releases:
# 0.7.1-ce102a6; 0.7.6-19aba91 (the toolchain-lock.json asset of GitHub
# release v0.7.6, tagged at 19aba911f597577fb99048aaca3a829f567d5bae);
# 0.7.7-369f367 (the toolchain-lock.json asset of GitHub release v0.7.7,
# tagged at 369f36777159dbfc775882584c415cdff17c7ba4; the asset's bytes,
# SHA256SUMS and GitHub's server-side digest agree); and 0.7.8-9b4648a (the
# toolchain-lock.json asset of GitHub release v0.7.8, tagged at
# 9b4648a85b11f367e6caaed25c2f8fef63c8e400; the same three agree).
# A directory chosen by the operator cannot admit new historical provenance.
# Supporting another previous release requires a reviewed digest addition.
_PUBLISHED_PREVIOUS_RECEIPTS = frozenset({
    "64598c9ffb2518f69950868d22b44b11143316e25879a69d6c57898587f501b0",
    "86ce4ad210edcff0091b53bbfbcbc844ffff7ccfe3c2767a53bbb60ec0d9a139",
    "cbca3ecb85d6f0ac236e0471afa4f25cf7a2cba9b84e53f731ed49130bfc1d90",
    "55f118dbfe0f96da49e7e74d619eb6df417a31469240603561931207c387a596",
})
BUILD_CONSTRAINTS = "build-constraints.txt"
_RELEASE_REQUIREMENT_INPUTS = (
    "deploy/release-runtime/requirements/coordination.txt",
    "deploy/release-runtime/requirements/operator.txt",
    "deploy/release-runtime/requirements/service.txt",
)
SHA256 = re.compile(r"[0-9a-f]{64}")
_DISABLED_PYCACHE_PREFIX = "/dev/null/agentic-toolchain-pycache-disabled"
_MAX_LOCK_BYTES = 64 * 1024
_MAX_WHEEL_BYTES = 128 * 1024 * 1024
_MAX_CONFIG_BYTES = 1024 * 1024
_MAX_RUNTIME_FILE_BYTES = 64 * 1024 * 1024
_MAX_RELEASE_SOURCE_BYTES = 256 * 1024 * 1024
_MAX_RELEASE_SOURCE_FILES = 10_000
_MAX_COMMAND_OUTPUT_BYTES = 8 * 1024 * 1024
_MAX_SERVICE_PUBLICATION_BYTES = 16 * 1024 * 1024
_SERVICE_RUNTIME_UID = 10001
_SERVICE_RUNTIME_GID = 10001
_POSTGRES_RUNTIME_UID = 999
_POSTGRES_RUNTIME_GID = 999
_SERVICE_PUBLICATION_KINDS = frozenset(
    {
        "operator-authorization",
        "policy-bundle",
        "provisioning-manifest",
        "secret",
    }
)
_SAFE_LOCAL_CONFIG = {
    "core.bare",
    "core.filemode",
    "core.hookspath",  # process environment overrides it with /dev/null
    "core.ignorecase",
    "core.logallrefupdates",
    "core.precomposeunicode",
    "core.repositoryformatversion",
    "extensions.worktreeconfig",
    "user.email",
    "user.name",
}
_SAFE_LOCAL_CONFIG_PATTERNS = (
    re.compile(r"branch\..+\.(merge|remote)"),
    re.compile(r"remote\..+\.(fetch|prune|pushurl|tagopt|url)"),
)
_WHEEL_METADATA_NAMES = ("METADATA", "WHEEL", "entry_points.txt", "top_level.txt")
_RUNTIME_TOOL_NAMES = ("docker", "git", "hash", "provisioner")
_EXPECTED_CONSOLE_SCRIPTS = {
    "agentic-review-workflow": "agentic_task.review_workflow:main",
    "agentic-coordinator-comment": "agentic_task.coordinator_comment:main",
    "agentic-coordinator-pr": "agentic_task.coordinator_pr:main",
    "agentic-active-binding": "agentic_task.active_binding:main",
    "agentic-claim-authority-mint": "agentic_task.claim_authority_mint:main",
    "agentic-continuity": "agentic_task.continuity:main",
    "agentic-operator-sign": "agentic_task.operator_signer:main",
    "agentic-pilot-provision": "agentic_task.pilot_provisioning:main",
    "agentic-pilot-service": "agentic_task.pilot_service:main",
    "agentic-pilot-watcher": "agentic_task.pilot_watcher:main",
    "agentic-pilot-worker": "agentic_task.pilot_worker:main",
    "agentic-policy-verify": "agentic_task.policy_verifier:main",
    "agentic-task": "agentic_task.cli:main",
}
_INSTALL_PROFILE_EXTRAS = {
    "coordination": (),
    "operator": ("operator",),
    "service": ("service",),
    "worker": ("service",),
}
_INSTALL_PROFILE_ENTRYPOINTS = {
    "coordination": ("agentic-continuity", "agentic-task"),
    "operator": (
        "agentic-active-binding",
        "agentic-claim-authority-mint",
        "agentic-coordinator-comment",
        "agentic-coordinator-pr",
        "agentic-operator-sign",
        "agentic-policy-verify",
        "agentic-review-workflow",
    ),
    "service": (
        "agentic-pilot-provision",
        "agentic-pilot-service",
    ),
    "worker": ("agentic-pilot-watcher", "agentic-pilot-worker"),
}
_INSTALL_PROFILE_REQUIRED_DISTRIBUTIONS = {
    "coordination": {"click", "jsonschema", "multi-agentic", "typer"},
    "operator": {
        "click",
        "cryptography",
        "jsonschema",
        "multi-agentic",
        "psycopg",
        "psycopg-binary",
        "pyjwt",
        "typer",
    },
    "service": {
        "click",
        "cryptography",
        "jsonschema",
        "multi-agentic",
        "psycopg",
        "psycopg-binary",
        "pyjwt",
        "typer",
        "uvicorn",
    },
    "worker": {
        "click",
        "cryptography",
        "jsonschema",
        "multi-agentic",
        "psycopg",
        "psycopg-binary",
        "pyjwt",
        "typer",
        "uvicorn",
    },
}
_INSTALL_PROFILE_IMPORT_PROBES = {
    "coordination": (),
    "operator": ("cryptography", "jwt", "psycopg", "psycopg_binary"),
    "service": ("cryptography", "jwt", "psycopg", "psycopg_binary", "uvicorn"),
    "worker": ("cryptography", "jwt", "psycopg", "psycopg_binary", "uvicorn"),
}
_LAUNCHER_TOOL_PROFILES = {
    "agentic-review-workflow": "operator",
    "agentic-coordinator-comment": "operator",
    "agentic-coordinator-pr": "operator",
    "agentic-active-binding": "operator",
    "agentic-claim-authority-mint": "operator",
    "agentic-continuity": "coordination",
    "agentic-operator-sign": "operator",
    "agentic-pilot-watcher": "worker",
    "agentic-pilot-worker": "worker",
    "agentic-policy-verify": "operator",
    "agentic-task": "coordination",
}
_LAUNCHER_MODULES = {
    name: _EXPECTED_CONSOLE_SCRIPTS[name].split(":", 1)[0] for name in _LAUNCHER_TOOL_PROFILES
}
_OPERATOR_SIGNER_OPERATIONS = {
    "pilot.credentials.rotate",
    "pilot.identity.provision",
    "pilot.policy.activate",
    "pilot.repository.rebind",
}
_ACTIVE_BINDING_READ_TOOLS = {"Glob", "Grep", "Read", "update_plan", "view_image"}
_WORKER_ENVIRONMENT_KEYS = {
    "AGENTIC_DOCKER_EXECUTABLE",
    "AGENTIC_DOCKER_SHA256",
    "AGENTIC_GIT_EXECUTABLE",
    "AGENTIC_GIT_READ_TOKEN_FILE",
    "AGENTIC_GIT_SHA256",
    "AGENTIC_GOVERNANCE_TOKEN_FILE",
    "AGENTIC_GOVERNANCE_URL",
    "AGENTIC_MODEL_API_KEY_FILE",
    "AGENTIC_MODEL_USAGE_LEDGER_FILE",
    "AGENTIC_POLICY_BUNDLE_FILE",
    "AGENTIC_POLICY_EVIDENCE_KEY_FILE",
    "AGENTIC_ROLLBACK_GIT_TOKEN_FILE",
    "AGENTIC_WORKER_ATTESTATION_KEY_FILE",
    "AGENTIC_WORKER_AUTHOR_EMAIL",
    "AGENTIC_WORKER_AUTHOR_NAME",
    "AGENTIC_WORKER_CATALOG_FILE",
    "AGENTIC_WORKER_LOCK_FILE",
    "AGENTIC_WORKER_PRINCIPAL_ID",
    "AGENTIC_WORKER_REPOSITORY",
    "AGENTIC_WORKER_ROLE",
    "AGENTIC_WORKER_VERIFICATION_COMMAND_JSON",
    "AGENTIC_WORKER_VERIFICATION_IMAGE",
}
_OPTIONAL_WORKER_ENVIRONMENT_KEYS = {"AGENTIC_ROLLBACK_GIT_TOKEN_FILE"}
_WATCHER_ENVIRONMENT_KEYS = {
    "AGENTIC_WATCHER_ASSIGNMENT_DELIVERY",
    "AGENTIC_GOVERNANCE_URL",
    "AGENTIC_GOVERNANCE_TOKEN_FILE",
    "AGENTIC_WORKER_REPOSITORY",
    "AGENTIC_WORKER_AUTHOR_NAME",
    "AGENTIC_WORKER_AUTHOR_EMAIL",
    "AGENTIC_WATCHER_PROJECT_ID",
    "AGENTIC_WATCHER_CLONE_ID",
    "AGENTIC_WATCHER_WORKTREE_ID",
    "AGENTIC_WATCHER_ROLE",
    "AGENTIC_WATCHER_RUNTIME",
    "AGENTIC_WATCHER_MODEL",
    "AGENTIC_WATCHER_JOURNAL_ROOT",
    "AGENTIC_WATCHER_WAKE_COMMAND_JSON",
    "AGENTIC_WATCHER_POLL_SECONDS",
    "AGENTIC_WATCHER_WAKE_TIMEOUT_SECONDS",
}
_OPTIONAL_WATCHER_ENVIRONMENT_KEYS = {
    "AGENTIC_WATCHER_ASSIGNMENT_DELIVERY",
    "AGENTIC_WATCHER_POLL_SECONDS",
    "AGENTIC_WATCHER_WAKE_TIMEOUT_SECONDS",
}


class VerificationError(RuntimeError):
    """The selected operator runtime or repository binding is unsafe."""


def _run_bounded(
    command: list[str],
    *,
    environment: dict[str, str],
    max_bytes: int,
    timeout: float = 5,
    pass_fds: tuple[int, ...] = (),
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a trusted executable without retaining attacker-sized output."""
    if max_bytes < 1:
        raise VerificationError("trusted subprocess output limit is invalid")
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
        pass_fds=pass_fds,
        cwd=cwd,
    )
    buffers = (bytearray(), bytearray())
    exceeded = threading.Event()
    reader_errors: list[BaseException] = []

    def drain(stream: Any, buffer: bytearray) -> None:
        try:
            while chunk := stream.read(65_536):
                if len(buffer) + len(chunk) > max_bytes:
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
        raise VerificationError(f"trusted subprocess output failed: {command[0]}")
    if exceeded.is_set():
        raise VerificationError(f"trusted subprocess output exceeded limit: {command[0]}")
    if timed_out:
        raise VerificationError(f"trusted subprocess timed out: {command[0]}")
    return subprocess.CompletedProcess(
        command,
        returncode,
        bytes(buffers[0]),
        bytes(buffers[1]),
    )


def _require_platform() -> None:
    if (
        os.name != "posix"
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
        or os.open not in os.supports_dir_fd
    ):
        raise VerificationError(
            "verified coordination currently requires POSIX no-follow descriptor support"
        )


def _absolute_normalized(path: Path, label: str) -> Path:
    text = os.fspath(path)
    if not path.is_absolute() or text != os.path.normpath(text):
        raise VerificationError(f"{label} must be an absolute normalized path")
    return path


def _safe_directory(marker: os.stat_result, display: Path) -> None:
    if (
        not stat.S_ISDIR(marker.st_mode)
        or marker.st_uid not in {0, os.getuid()}
        or stat.S_IMODE(marker.st_mode) & 0o022
    ):
        raise VerificationError(f"unsafe directory in trusted path: {display}")


def _reject_fd_access_controls(descriptor: int, display: Path) -> None:
    """Reject writable ACL grants on the exact already-opened object."""
    if sys.platform == "darwin":
        # ``ls -e PATH`` is pathname-racy.  Darwin exposes descriptor-bound
        # extended ACL inspection through acl_get_fd_np(ACL_TYPE_EXTENDED).
        import ctypes

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.acl_get_fd_np.restype = ctypes.c_void_p
        libc.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t)]
        libc.acl_to_text.restype = ctypes.c_void_p
        libc.acl_free.argtypes = [ctypes.c_void_p]
        libc.acl_free.restype = ctypes.c_int
        acl = libc.acl_get_fd_np(descriptor, 0x00000100)
        if not acl:
            error = ctypes.get_errno()
            if error == errno.ENOENT:
                return
            raise VerificationError(f"could not inspect access controls: {display}")
        text_pointer: int | None = None
        try:
            length = ctypes.c_ssize_t()
            text_pointer = libc.acl_to_text(acl, ctypes.byref(length))
            if not text_pointer:
                raise VerificationError(f"could not inspect access controls: {display}")
            try:
                acl_text = ctypes.string_at(text_pointer, length.value).decode("utf-8", "strict")
            except UnicodeError as exc:
                raise VerificationError(f"invalid access controls: {display}") from exc
            for raw_entry in acl_text.splitlines():
                entry = raw_entry.strip().lower()
                if not entry or entry.startswith("!#acl") or ":deny:" in entry:
                    continue
                # Any allow ACE can expand access beyond the reviewed Unix
                # mode.  Fail closed instead of interpreting display text.
                raise VerificationError(f"unsupported access controls: {display}")
        finally:
            if text_pointer:
                libc.acl_free(text_pointer)
            libc.acl_free(acl)
        return

    listxattr = getattr(os, "listxattr", None)
    attributes: set[str] = set()
    if listxattr is not None:
        try:
            attributes = set(listxattr(descriptor))
        except OSError as exc:
            if exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise VerificationError(f"could not inspect access controls: {display}") from exc
    acl_attributes = {
        "com.apple.acl.text",
        "system.posix_acl_access",
        "system.posix_acl_default",
    }
    # Linux/POSIX ACL xattrs are binary and platform-specific.  Without a
    # trusted parser we cannot prove that they add no writer, so fail closed.
    if attributes.intersection(acl_attributes):
        raise VerificationError(f"trusted path has unsupported access controls: {display}")


def _open_directory_chain(path: Path, label: str) -> int:
    """Open an absolute directory without following any pathname component."""
    _absolute_normalized(path, label)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open("/", flags)
    try:
        _safe_directory(os.fstat(descriptor), Path("/"))
        _reject_fd_access_controls(descriptor, Path("/"))
        current = Path("/")
        for component in path.parts[1:]:
            marker = os.stat(component, dir_fd=descriptor, follow_symlinks=False)
            current /= component
            if stat.S_ISLNK(marker.st_mode):
                raise VerificationError(f"symlinked {label} component: {current}")
            _safe_directory(marker, current)
            child = os.open(component, flags, dir_fd=descriptor)
            opened = os.fstat(child)
            if (opened.st_dev, opened.st_ino) != (marker.st_dev, marker.st_ino):
                os.close(child)
                raise VerificationError(f"{label} changed while opening: {current}")
            _reject_fd_access_controls(child, current)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _open_publication_directory_chain(
    path: Path,
    label: str,
    *,
    allowed_uids: frozenset[int],
    final_uid: int,
    final_mode: int = 0o700,
) -> int:
    """Open a root-mediated publication tree without following any component."""

    _absolute_normalized(path, label)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open("/", flags)
    try:
        current = Path("/")
        for component in path.parts[1:]:
            marker = os.stat(component, dir_fd=descriptor, follow_symlinks=False)
            current /= component
            if (
                stat.S_ISLNK(marker.st_mode)
                or not stat.S_ISDIR(marker.st_mode)
                or marker.st_uid not in allowed_uids
                or stat.S_IMODE(marker.st_mode) & 0o022
            ):
                raise VerificationError(f"unsafe {label} component: {current}")
            child = os.open(component, flags, dir_fd=descriptor)
            opened = os.fstat(child)
            if (opened.st_dev, opened.st_ino) != (marker.st_dev, marker.st_ino):
                os.close(child)
                raise VerificationError(f"{label} changed while opening: {current}")
            _reject_fd_access_controls(child, current)
            os.close(descriptor)
            descriptor = child
        final = os.fstat(descriptor)
        if final.st_uid != final_uid or stat.S_IMODE(final.st_mode) != final_mode:
            raise VerificationError(
                f"{label} must be owned by uid {final_uid} with mode {final_mode:04o}"
            )
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _read_regular_at(
    directory_fd: int,
    name: str,
    display: Path,
    *,
    executable: bool = False,
    max_bytes: int | None = None,
    allow_root_hardlinks: bool = False,
) -> bytes:
    if "/" in name or name in {"", ".", ".."}:
        raise VerificationError(f"unsafe trusted filename: {display}")
    before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(name, flags, dir_fd=directory_fd)
    try:
        opened = os.fstat(descriptor)
        mode = stat.S_IMODE(opened.st_mode)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_nlink != 1 and not (allow_root_hardlinks and opened.st_uid == 0))
            or opened.st_uid not in {0, os.getuid()}
            or mode & 0o022
            or (executable and mode & 0o111 == 0)
            or (before.st_dev, before.st_ino, before.st_size)
            != (opened.st_dev, opened.st_ino, opened.st_size)
        ):
            raise VerificationError(f"unsafe trusted file: {display}")
        _reject_fd_access_controls(descriptor, display)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise VerificationError(f"trusted file is too large: {display}")
        after = os.fstat(descriptor)
        if (
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
            opened.st_nlink,
        ) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
            after.st_nlink,
        ):
            raise VerificationError(f"trusted file changed while read: {display}")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _package_files(package_root: Path) -> dict[str, bytes]:
    root_fd = _open_directory_chain(package_root, "operator package root")
    files: dict[str, bytes] = {}

    def scan(directory_fd: int, relative: PurePosixPath) -> None:
        for name in sorted(os.listdir(directory_fd)):
            marker = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            child_relative = relative / name
            display = package_root / Path(*child_relative.parts)
            if stat.S_ISLNK(marker.st_mode):
                raise VerificationError(f"symlinked operator package path: {display}")
            if stat.S_ISDIR(marker.st_mode):
                if name == "__pycache__":
                    raise VerificationError(
                        f"operator package must not contain cached bytecode: {display}"
                    )
                _safe_directory(marker, display)
                child_fd = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=directory_fd,
                )
                try:
                    opened = os.fstat(child_fd)
                    if (opened.st_dev, opened.st_ino) != (marker.st_dev, marker.st_ino):
                        raise VerificationError(
                            f"operator package changed while opening: {display}"
                        )
                    _reject_fd_access_controls(child_fd, display)
                    scan(child_fd, child_relative)
                finally:
                    os.close(child_fd)
                continue
            if name.endswith((".pyc", ".pyo")):
                raise VerificationError(
                    f"operator package must not contain cached bytecode: {display}"
                )
            if not stat.S_ISREG(marker.st_mode):
                raise VerificationError(f"non-regular operator package path: {display}")
            key = (PurePosixPath("agentic_task") / child_relative).as_posix()
            files[key] = _read_regular_at(directory_fd, name, display)

    try:
        scan(root_fd, PurePosixPath())
    finally:
        os.close(root_fd)
    if not files:
        raise VerificationError("operator package is empty")
    return files


def _site_files(site_root: Path) -> dict[str, bytes]:
    """Read the complete import root through held, no-follow descriptors."""
    root_fd = _open_directory_chain(site_root, "site-packages")
    found: dict[str, bytes] = {}

    def scan(directory_fd: int, relative: PurePosixPath) -> None:
        for name in sorted(os.listdir(directory_fd)):
            marker = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            child_relative = relative / name
            display = site_root / Path(*child_relative.parts)
            if stat.S_ISLNK(marker.st_mode):
                raise VerificationError(f"symlinked operator runtime path: {display}")
            if stat.S_ISDIR(marker.st_mode):
                if name == "__pycache__":
                    raise VerificationError(
                        f"operator runtime must not contain cached bytecode: {display}"
                    )
                _safe_directory(marker, display)
                child_fd = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=directory_fd,
                )
                try:
                    opened = os.fstat(child_fd)
                    if (opened.st_dev, opened.st_ino) != (marker.st_dev, marker.st_ino):
                        raise VerificationError(
                            f"operator runtime changed while opening: {display}"
                        )
                    _reject_fd_access_controls(child_fd, display)
                    scan(child_fd, child_relative)
                finally:
                    os.close(child_fd)
                continue
            if not stat.S_ISREG(marker.st_mode):
                raise VerificationError(f"non-regular operator runtime path: {display}")
            if name.endswith((".pyc", ".pyo")):
                raise VerificationError(
                    f"operator runtime must not contain cached bytecode: {display}"
                )
            found[child_relative.as_posix()] = _read_regular_at(
                directory_fd,
                name,
                display,
            )

    try:
        scan(root_fd, PurePosixPath())
    finally:
        os.close(root_fd)
    return found


def _runtime_stdlib_files(stdlib_root: Path) -> dict[str, bytes]:
    """Inventory the importable base stdlib, excluding disabled inputs.

    ``-S`` excludes base ``site-packages`` and the configured pycache prefix
    prevents reads from conventional ``__pycache__`` directories.  The
    platform build's linker-only ``config-*`` directory is not an import root.
    Everything else is descriptor-read and must be regular and unlinked.
    """
    root_fd = _open_directory_chain(stdlib_root, "base Python stdlib")
    found: dict[str, bytes] = {}

    def scan(directory_fd: int, relative: PurePosixPath) -> None:
        for name in sorted(os.listdir(directory_fd)):
            if name == "__pycache__":
                continue
            if not relative.parts and (name == "site-packages" or name.startswith("config-")):
                continue
            marker = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            child_relative = relative / name
            display = stdlib_root / Path(*child_relative.parts)
            if stat.S_ISLNK(marker.st_mode):
                raise VerificationError(f"symlinked base Python stdlib path: {display}")
            if stat.S_ISDIR(marker.st_mode):
                _safe_directory(marker, display)
                child_fd = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=directory_fd,
                )
                try:
                    opened = os.fstat(child_fd)
                    if (opened.st_dev, opened.st_ino) != (marker.st_dev, marker.st_ino):
                        raise VerificationError(
                            f"base Python stdlib changed while opening: {display}"
                        )
                    _reject_fd_access_controls(child_fd, display)
                    scan(child_fd, child_relative)
                finally:
                    os.close(child_fd)
                continue
            if not stat.S_ISREG(marker.st_mode):
                raise VerificationError(f"non-regular base Python stdlib path: {display}")
            if name.endswith((".pyc", ".pyo")):
                raise VerificationError(f"legacy base Python bytecode is not allowed: {display}")
            found[child_relative.as_posix()] = _read_regular_at(
                directory_fd,
                name,
                display,
                max_bytes=_MAX_RUNTIME_FILE_BYTES,
            )

    try:
        scan(root_fd, PurePosixPath())
    finally:
        os.close(root_fd)
    if not found:
        raise VerificationError("base Python stdlib is empty")
    return found


def _tree_digest(files: dict[str, bytes]) -> str:
    inventory = {
        name: hashlib.sha256(content).hexdigest()
        for name, content in sorted(files.items())
        if name != EMBEDDED_LOCK
    }
    return hashlib.sha256(
        json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _valid_distribution_specification(name: object, spec: object) -> bool:
    if (
        not isinstance(name, str)
        or not name
        or _canonical_distribution_name(name) != name
        or not isinstance(spec, dict)
    ):
        return False
    artifact = spec.get("artifact")
    return bool(
        set(spec) == {"artifact", "version", "tree_sha256"}
        and isinstance(spec.get("version"), str)
        and spec["version"]
        and isinstance(spec.get("tree_sha256"), str)
        and SHA256.fullmatch(spec["tree_sha256"])
        and isinstance(artifact, dict)
        and set(artifact) == {"filename", "sha256"}
        and isinstance(artifact.get("filename"), str)
        and artifact["filename"].endswith(".whl")
        and isinstance(artifact.get("sha256"), str)
        and SHA256.fullmatch(artifact["sha256"])
    )


CANONICAL_SOURCE_REPOSITORY = "https://github.com/TobiasEdman/multi-agentic-coordination.git"
# Releases up to 0.7.9 were published from the private predecessor repository
# under its earlier name, so their locks, and the lock of every installation
# made from them, name it. It stays an admissible source repository.
SOURCE_REPOSITORIES = (
    CANONICAL_SOURCE_REPOSITORY,
    "https://github.com/TobiasEdman/multi-agentic.git",
)


def _load_lock_provenance(content: bytes) -> dict[str, Any]:
    """Read the stable release envelope without interpreting runtime profiles."""
    try:
        value = json.loads(content)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise VerificationError("toolchain lock is not valid JSON") from exc
    required = {
        "schema_version",
        "package",
        "package_file_count",
        "package_tree_sha256",
        "runtime_profiles",
    }
    if not isinstance(value, dict) or set(value) != required or value.get("schema_version") != "3":
        raise VerificationError("toolchain lock has an invalid shape")
    package = value.get("package")
    profiles = value.get("runtime_profiles")
    if (
        not isinstance(package, dict)
        or set(package) != {"name", "preflight", "reviewed_source", "version", "wheel"}
        or package.get("name") != "multi-agentic"
        or not isinstance(package.get("version"), str)
        or not isinstance(value.get("package_file_count"), int)
        or value["package_file_count"] < 1
        or not isinstance(value.get("package_tree_sha256"), str)
        or SHA256.fullmatch(value["package_tree_sha256"]) is None
        or not isinstance(profiles, dict)
        or not profiles
    ):
        raise VerificationError("toolchain lock has an invalid shape")
    source = package.get("reviewed_source")
    preflight = package.get("preflight")
    wheel = package.get("wheel")
    if (
        not isinstance(source, dict)
        or set(source) != {"commit", "repository", "uv_lock_sha256"}
        or source.get("repository") not in SOURCE_REPOSITORIES
        or not isinstance(source.get("commit"), str)
        or re.fullmatch(r"[0-9a-f]{40}", source["commit"]) is None
        or not isinstance(source.get("uv_lock_sha256"), str)
        or SHA256.fullmatch(source["uv_lock_sha256"]) is None
        or not isinstance(preflight, dict)
        or set(preflight) != {"filename", "sha256"}
        or preflight.get("filename") != "verified_toolchain.py"
        or not isinstance(preflight.get("sha256"), str)
        or SHA256.fullmatch(preflight["sha256"]) is None
        or not isinstance(wheel, dict)
        or set(wheel) != {"embedded_lock_sha256", "filename", "metadata_sha256", "sha256"}
        or wheel.get("filename") != f"multi_agentic-{package['version']}-py3-none-any.whl"
        or not isinstance(wheel.get("sha256"), str)
        or SHA256.fullmatch(wheel["sha256"]) is None
        or not isinstance(wheel.get("embedded_lock_sha256"), str)
        or SHA256.fullmatch(wheel["embedded_lock_sha256"]) is None
        or not isinstance(wheel.get("metadata_sha256"), dict)
        or set(wheel["metadata_sha256"]) != set(_WHEEL_METADATA_NAMES)
        or any(
            not isinstance(digest, str) or SHA256.fullmatch(digest) is None
            for digest in wheel["metadata_sha256"].values()
        )
    ):
        raise VerificationError("toolchain package provenance is invalid")
    return value


def _load_lock(content: bytes) -> dict[str, Any]:
    value = _load_lock_provenance(content)
    for profile_key, profile in value["runtime_profiles"].items():
        if (
            not isinstance(profile_key, str)
            or not isinstance(profile, dict)
            or set(profile)
            != {
                "authentication",
                "distributions",
                "install_profiles",
                "platform",
                "python",
                "tools",
            }
        ):
            raise VerificationError("toolchain runtime profile is invalid")
        runtime_platform = profile.get("platform")
        runtime_python = profile.get("python")
        authentication = profile.get("authentication")
        distributions = profile.get("distributions")
        install_profiles = profile.get("install_profiles")
        runtime_tools = profile.get("tools")
        runtime_version = (
            runtime_python.get("version") if isinstance(runtime_python, dict) else None
        )
        version_match = (
            re.fullmatch(
                r"(?P<major>[0-9]+)\.(?P<minor>[0-9]+)\.(?P<patch>[0-9]+)", runtime_version
            )
            if isinstance(runtime_version, str)
            else None
        )
        expected_python_names = (
            [
                "python",
                f"python{version_match.group('major')}",
                f"python{version_match.group('major')}.{version_match.group('minor')}",
            ]
            if version_match is not None
            else None
        )
        expected_cache_tag = (
            f"cpython-{version_match.group('major')}{version_match.group('minor')}"
            if version_match is not None
            else None
        )
        if (
            not isinstance(runtime_platform, dict)
            or set(runtime_platform)
            != {"compatibility_tag", "machine", "python_cache_tag", "system"}
            or any(not isinstance(item, str) or not item for item in runtime_platform.values())
            or not _valid_runtime_compatibility_tag(runtime_platform)
            or profile_key
            != "-".join(
                runtime_platform[name] for name in ("system", "machine", "python_cache_tag")
            )
            or not isinstance(runtime_python, dict)
            or set(runtime_python)
            != {
                "base_executable_relative_path",
                "base_executable_sha256",
                "implementation",
                "runtime_library_relative_path",
                "runtime_library_sha256",
                "stdlib_file_count",
                "stdlib_tree_sha256",
                "venv_python_names",
                "version",
            }
            or runtime_python.get("implementation") != "cpython"
            or not isinstance(runtime_python.get("version"), str)
            or not isinstance(runtime_python.get("stdlib_file_count"), int)
            or runtime_python["stdlib_file_count"] < 1
            or not isinstance(runtime_python.get("base_executable_sha256"), str)
            or SHA256.fullmatch(runtime_python["base_executable_sha256"]) is None
            or not isinstance(runtime_python.get("base_executable_relative_path"), str)
            or not runtime_python["base_executable_relative_path"]
            or runtime_python["base_executable_relative_path"]
            != PurePosixPath(runtime_python["base_executable_relative_path"]).as_posix()
            or PurePosixPath(runtime_python["base_executable_relative_path"]).is_absolute()
            or ".." in PurePosixPath(runtime_python["base_executable_relative_path"]).parts
            or not isinstance(runtime_python.get("stdlib_tree_sha256"), str)
            or SHA256.fullmatch(runtime_python["stdlib_tree_sha256"]) is None
            or not isinstance(runtime_python.get("runtime_library_relative_path"), str)
            or not runtime_python["runtime_library_relative_path"]
            or runtime_python["runtime_library_relative_path"]
            != PurePosixPath(runtime_python["runtime_library_relative_path"]).as_posix()
            or PurePosixPath(runtime_python["runtime_library_relative_path"]).is_absolute()
            or ".." in PurePosixPath(runtime_python["runtime_library_relative_path"]).parts
            or "\\" in runtime_python["runtime_library_relative_path"]
            or not isinstance(runtime_python.get("runtime_library_sha256"), str)
            or SHA256.fullmatch(runtime_python["runtime_library_sha256"]) is None
            or not isinstance(runtime_python.get("venv_python_names"), list)
            or runtime_python["venv_python_names"] != expected_python_names
            or runtime_platform["python_cache_tag"] != expected_cache_tag
            or not isinstance(authentication, dict)
            or set(authentication) != {"credential_helper"}
            or authentication["credential_helper"] is not None
            or not isinstance(distributions, dict)
            or not distributions
            or any(
                not isinstance(name, str) or not isinstance(spec, dict)
                for name, spec in distributions.items()
            )
            or not isinstance(install_profiles, dict)
            or set(install_profiles) != set(_INSTALL_PROFILE_EXTRAS)
            or not isinstance(runtime_tools, dict)
            or set(runtime_tools) != set(_RUNTIME_TOOL_NAMES)
            or any(
                not isinstance(tool, dict)
                or set(tool) != {"relative_path", "sha256"}
                or not isinstance(tool.get("relative_path"), str)
                or not tool["relative_path"]
                or tool["relative_path"] != PurePosixPath(tool["relative_path"]).as_posix()
                or PurePosixPath(tool["relative_path"]).is_absolute()
                or ".." in PurePosixPath(tool["relative_path"]).parts
                or not isinstance(tool.get("sha256"), str)
                or SHA256.fullmatch(tool["sha256"]) is None
                for tool in runtime_tools.values()
            )
        ):
            raise VerificationError("toolchain runtime profile is invalid")
        for name, install_profile in install_profiles.items():
            if (
                not isinstance(install_profile, dict)
                or set(install_profile) != {"additional_distributions", "entrypoints", "extras"}
                or install_profile.get("entrypoints") != list(_INSTALL_PROFILE_ENTRYPOINTS[name])
                or install_profile.get("extras") != list(_INSTALL_PROFILE_EXTRAS[name])
                or not isinstance(install_profile.get("additional_distributions"), dict)
                or set(install_profile["additional_distributions"]).intersection(distributions)
            ):
                raise VerificationError("toolchain install profile is invalid")
        assigned_entrypoints = [
            entrypoint
            for install_profile in install_profiles.values()
            for entrypoint in install_profile["entrypoints"]
        ]
        if len(assigned_entrypoints) != len(set(assigned_entrypoints)) or set(
            assigned_entrypoints
        ) != set(_EXPECTED_CONSOLE_SCRIPTS):
            raise VerificationError("toolchain entrypoint profile matrix is invalid")
        all_distributions = [
            distributions,
            *(
                install_profile["additional_distributions"]
                for install_profile in install_profiles.values()
            ),
        ]
        for distribution_set in all_distributions:
            if any(
                not _valid_distribution_specification(name, spec)
                for name, spec in distribution_set.items()
            ):
                raise VerificationError("toolchain distribution lock is invalid")
    return value


def _lock_contract(lock: dict[str, Any]) -> dict[str, Any]:
    """Normalize provenance that can exist only in detached release metadata."""
    normalized = json.loads(json.dumps(lock))
    normalized["package"]["reviewed_source"]["commit"] = "0" * 40
    normalized["package"]["wheel"]["sha256"] = "0" * 64
    normalized["package"]["wheel"]["embedded_lock_sha256"] = "0" * 64
    for profile in normalized["runtime_profiles"].values():
        profile["distributions"]["multi-agentic"]["artifact"]["sha256"] = "0" * 64
    return normalized


def _canonical_lock_bytes(lock: dict[str, Any]) -> bytes:
    return (json.dumps(lock, indent=2) + "\n").encode()


def _require_published_package(lock: dict[str, Any]) -> None:
    """Require the release envelope to identify a published package."""
    zero = "0" * 64
    package = lock["package"]
    if (
        package["reviewed_source"]["commit"] == "0" * 40
        or package["reviewed_source"]["uv_lock_sha256"] == zero
        or package["preflight"]["sha256"] == zero
        or package["wheel"]["sha256"] == zero
        or package["wheel"]["embedded_lock_sha256"] == zero
        or any(digest == zero for digest in package["wheel"]["metadata_sha256"].values())
        or lock["package_tree_sha256"] == zero
        or lock["package_file_count"] < 10
    ):
        raise VerificationError("operator lock contains unpublished package provenance")


def _require_published_lock(lock: dict[str, Any]) -> None:
    """Reject every placeholder in every advertised runtime profile."""
    _require_published_package(lock)
    zero = "0" * 64
    for profile in lock["runtime_profiles"].values():
        runtime_python = profile["python"]
        if (
            runtime_python["base_executable_sha256"] == zero
            or runtime_python["runtime_library_sha256"] == zero
            or runtime_python["stdlib_tree_sha256"] == zero
            or runtime_python["stdlib_file_count"] < 10
            or len(runtime_python["venv_python_names"]) < 3
            or any(tool["sha256"] == zero for tool in profile["tools"].values())
        ):
            raise VerificationError("operator lock contains an unpublished runtime profile")
        for name, install_profile in profile["install_profiles"].items():
            distributions = {
                **profile["distributions"],
                **install_profile["additional_distributions"],
            }
            if not _INSTALL_PROFILE_REQUIRED_DISTRIBUTIONS[name].issubset(distributions) or any(
                specification["tree_sha256"] == zero
                or specification["artifact"]["sha256"] == zero
                or not _artifact_matches_profile(
                    specification["artifact"]["filename"], profile["platform"]
                )
                for specification in distributions.values()
            ):
                raise VerificationError("operator lock contains an unpublished install profile")


def _valid_runtime_compatibility_tag(runtime_platform: dict[str, str]) -> bool:
    machine = re.escape(runtime_platform["machine"].lower().replace("-", "_"))
    compatibility_tag = runtime_platform["compatibility_tag"]
    if runtime_platform["system"] == "Darwin":
        return re.fullmatch(rf"macosx_[0-9]+_[0-9]+_{machine}", compatibility_tag) is not None
    if runtime_platform["system"] == "Linux":
        return re.fullmatch(rf"manylinux_[0-9]+_[0-9]+_{machine}", compatibility_tag) is not None
    return False


def _platform_tag_matches_profile(platform_tag: str, runtime_platform: dict[str, str]) -> bool:
    machine = runtime_platform["machine"].lower().replace("-", "_")
    compatibility = runtime_platform["compatibility_tag"]
    if runtime_platform["system"] == "Darwin":
        candidate = re.fullmatch(r"macosx_([0-9]+)_([0-9]+)_([a-z0-9_]+)", platform_tag)
        maximum = re.fullmatch(r"macosx_([0-9]+)_([0-9]+)_([a-z0-9_]+)", compatibility)
        return (
            candidate is not None
            and maximum is not None
            and candidate.group(3) == maximum.group(3) == machine
            and tuple(map(int, candidate.groups()[:2])) <= tuple(map(int, maximum.groups()[:2]))
        )
    if runtime_platform["system"] != "Linux":
        return False
    maximum = re.fullmatch(r"manylinux_([0-9]+)_([0-9]+)_([a-z0-9_]+)", compatibility)
    candidate = re.fullmatch(r"manylinux_([0-9]+)_([0-9]+)_([a-z0-9_]+)", platform_tag)
    if candidate is None:
        legacy = re.fullmatch(r"manylinux(1|2010|2014)_([a-z0-9_]+)", platform_tag)
        if legacy is None:
            return False
        legacy_versions = {"1": (2, 5), "2010": (2, 12), "2014": (2, 17)}
        candidate_version = legacy_versions[legacy.group(1)]
        candidate_machine = legacy.group(2)
    else:
        candidate_version = tuple(map(int, candidate.groups()[:2]))
        candidate_machine = candidate.group(3)
    return (
        maximum is not None
        and candidate_machine == maximum.group(3) == machine
        and candidate_version <= tuple(map(int, maximum.groups()[:2]))
    )


def _artifact_matches_profile(filename: str, runtime_platform: dict[str, str]) -> bool:
    """Require each advertised wheel tag to be usable by its named profile."""
    implementation_tag = runtime_platform["python_cache_tag"].removeprefix("cpython-")
    expected_python = f"cp{implementation_tag}"
    expected_cpython = re.fullmatch(r"cp([0-9])([0-9]+)", expected_python)
    system = runtime_platform["system"]
    for tag in _wheel_filename_tags(filename):
        python_tag, abi_tag, platform_tag = tag.split("-", 2)
        if python_tag == "py3" and abi_tag == "none" and platform_tag == "any":
            return True
        if abi_tag == "abi3":
            artifact_cpython = re.fullmatch(r"cp([0-9])([0-9]+)", python_tag)
            if (
                artifact_cpython is None
                or expected_cpython is None
                or artifact_cpython.group(1) != expected_cpython.group(1)
                or tuple(map(int, artifact_cpython.groups()))
                > tuple(map(int, expected_cpython.groups()))
            ):
                continue
        elif python_tag != expected_python or abi_tag != expected_python:
            continue
        if system in {"Darwin", "Linux"} and _platform_tag_matches_profile(
            platform_tag, runtime_platform
        ):
            return True
    return False


def _read_external_file(path: Path, label: str, maximum: int) -> bytes:
    path = _absolute_normalized(path, label)
    parent_fd = _open_directory_chain(path.parent, f"{label} parent")
    try:
        return _read_regular_at(parent_fd, path.name, path, max_bytes=maximum)
    finally:
        os.close(parent_fd)


def _read_external_lock(path: Path) -> bytes:
    return _read_external_file(path, "bootstrap lock", _MAX_LOCK_BYTES)


def _verify_wheel(path: Path, lock: dict[str, Any]) -> None:
    path = _absolute_normalized(path, "operator wheel")
    wheel = lock["package"]["wheel"]
    if path.name != wheel["filename"]:
        raise VerificationError("operator wheel filename differs from the reviewed artifact")
    parent_fd = _open_directory_chain(path.parent, "operator wheel parent")
    try:
        content = _read_regular_at(parent_fd, path.name, path, max_bytes=_MAX_WHEEL_BYTES)
    finally:
        os.close(parent_fd)
    if hashlib.sha256(content).hexdigest() != wheel["sha256"]:
        raise VerificationError("operator wheel differs from the reviewed artifact digest")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            matches = [info for info in archive.infolist() if info.filename == EMBEDDED_LOCK]
            if len(matches) != 1:
                raise VerificationError("operator wheel has an ambiguous embedded lock")
            embedded = archive.read(matches[0])
    except zipfile.BadZipFile as exc:
        raise VerificationError("operator wheel is not a valid wheel archive") from exc
    if hashlib.sha256(embedded).hexdigest() != wheel["embedded_lock_sha256"]:
        raise VerificationError("operator wheel embedded-lock digest differs from release metadata")
    _package_files, metadata_digests = _wheel_release_inventory(path)
    if metadata_digests != wheel["metadata_sha256"]:
        raise VerificationError("operator wheel installer metadata differs from release provenance")


def _parsed_wheel_metadata(content: bytes, label: str) -> Any:
    try:
        message = BytesParser(policy=policy.strict).parsebytes(content)
    except (UnicodeError, ValueError) as exc:
        raise VerificationError(f"release wheel {label} is invalid") from exc
    if message.defects:
        raise VerificationError(f"release wheel {label} is ambiguous")
    return message


def _validate_wheel_installer_metadata(
    archive_files: dict[str, bytes], dist_info: str, version: str
) -> dict[str, str]:
    metadata_name = f"{dist_info}/METADATA"
    wheel_name = f"{dist_info}/WHEEL"
    entry_points_name = f"{dist_info}/entry_points.txt"
    top_level_name = f"{dist_info}/top_level.txt"

    package_metadata = _parsed_wheel_metadata(archive_files[metadata_name], "METADATA")
    if (
        package_metadata.get_all("Name", []) != ["multi-agentic"]
        or package_metadata.get_all("Version", []) != [version]
        or package_metadata.get_all("Requires-Python", []) != [">=3.11"]
    ):
        raise VerificationError("release wheel package identity metadata is invalid")

    wheel_metadata = _parsed_wheel_metadata(archive_files[wheel_name], "WHEEL")
    if (
        wheel_metadata.get_all("Wheel-Version", []) != ["1.0"]
        or wheel_metadata.get_all("Root-Is-Purelib", []) != ["true"]
        or wheel_metadata.get_all("Tag", []) != ["py3-none-any"]
        or len(wheel_metadata.get_all("Generator", [])) != 1
    ):
        raise VerificationError("release wheel installation metadata is invalid")

    expected_entry_points = "[console_scripts]\n" + "".join(
        f"{name} = {_EXPECTED_CONSOLE_SCRIPTS[name]}\n"
        for name in sorted(_EXPECTED_CONSOLE_SCRIPTS)
    )
    try:
        entry_points = archive_files[entry_points_name].decode("utf-8", "strict")
        top_level = archive_files[top_level_name].decode("utf-8", "strict")
    except UnicodeError as exc:
        raise VerificationError("release wheel installer metadata is not UTF-8") from exc
    if entry_points != expected_entry_points:
        raise VerificationError("release wheel console scripts differ from the allowlist")
    if top_level != "agentic_task\n":
        raise VerificationError("release wheel top-level import metadata is invalid")

    return {
        name: hashlib.sha256(archive_files[f"{dist_info}/{name}"]).hexdigest()
        for name in _WHEEL_METADATA_NAMES
    }


def _wheel_release_inventory(path: Path) -> tuple[dict[str, bytes], dict[str, str]]:
    path = _absolute_normalized(path, "release wheel")
    parent_fd = _open_directory_chain(path.parent, "release wheel parent")
    try:
        wheel_bytes = _read_regular_at(parent_fd, path.name, path, max_bytes=_MAX_WHEEL_BYTES)
    finally:
        os.close(parent_fd)
    wheel_match = re.fullmatch(
        r"multi_agentic-(?P<version>[A-Za-z0-9_.!+]+)-py3-none-any\.whl", path.name
    )
    if wheel_match is None:
        raise VerificationError("release wheel filename is not canonical")
    dist_info = f"multi_agentic-{wheel_match.group('version')}.dist-info"
    allowed_metadata = {
        f"{dist_info}/METADATA",
        f"{dist_info}/RECORD",
        f"{dist_info}/WHEEL",
        f"{dist_info}/entry_points.txt",
        f"{dist_info}/licenses/LICENSE",
        f"{dist_info}/top_level.txt",
    }
    package: dict[str, bytes] = {}
    archive_files: dict[str, bytes] = {}
    total = 0
    with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as archive:
        names: set[str] = set()
        for info in archive.infolist():
            name = info.filename
            relative = PurePosixPath(name)
            if (
                name in names
                or relative.is_absolute()
                or ".." in relative.parts
                or "\\" in name
                or any(ord(character) < 32 for character in name)
                or stat.S_ISLNK((info.external_attr >> 16) & 0o177777)
            ):
                raise VerificationError("release wheel contains an unsafe archive entry")
            names.add(name)
            if info.is_dir():
                continue
            total += info.file_size
            if total > _MAX_WHEEL_BYTES:
                raise VerificationError("release wheel payload is too large")
            content = archive.read(info)
            archive_files[name] = content
            if name.startswith("agentic_task/"):
                package[name] = content
            elif name not in allowed_metadata:
                raise VerificationError(
                    f"release wheel contains undeclared installable payload: {name}"
                )
    if EMBEDDED_LOCK not in package:
        raise VerificationError("release wheel is missing its embedded lock")
    if not allowed_metadata.issubset(archive_files):
        raise VerificationError("release wheel is missing required distribution metadata")
    record_name = f"{dist_info}/RECORD"
    try:
        record_rows = list(csv.reader(io.StringIO(archive_files[record_name].decode("utf-8"))))
    except (UnicodeError, csv.Error) as exc:
        raise VerificationError("release wheel RECORD is invalid") from exc
    recorded: set[str] = set()
    for row in record_rows:
        if len(row) != 3:
            raise VerificationError("release wheel RECORD has an ambiguous row")
        name, digest, size = row
        if name in recorded or name not in archive_files:
            raise VerificationError("release wheel RECORD inventory differs from the archive")
        recorded.add(name)
        if name == record_name:
            if digest or size:
                raise VerificationError("release wheel RECORD must not self-hash")
            continue
        expected_digest = (
            base64.urlsafe_b64encode(hashlib.sha256(archive_files[name]).digest())
            .rstrip(b"=")
            .decode()
        )
        if digest != f"sha256={expected_digest}" or size != str(len(archive_files[name])):
            raise VerificationError("release wheel RECORD digest differs from the archive")
    if recorded != set(archive_files):
        raise VerificationError("release wheel RECORD does not claim every archive payload")
    metadata_digests = _validate_wheel_installer_metadata(
        archive_files, dist_info, wheel_match.group("version")
    )
    return package, metadata_digests


def _wheel_package_files(path: Path) -> dict[str, bytes]:
    return _wheel_release_inventory(path)[0]


def _reviewed_git_environment() -> dict[str, str]:
    environment = {
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_GRAFT_FILE": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": "C",
        "PATH": "/usr/bin:/bin",
    }
    generation_config = (
        ("core.attributesFile", "/dev/null"),
        ("core.fsmonitor", "false"),
        ("core.hooksPath", "/dev/null"),
        ("credential.helper", ""),
        ("diff.external", ""),
        ("filter.lfs.process", ""),
        ("filter.lfs.clean", ""),
        ("filter.lfs.smudge", ""),
    )
    environment["GIT_CONFIG_COUNT"] = str(len(generation_config))
    for index, (key, value) in enumerate(generation_config):
        environment[f"GIT_CONFIG_KEY_{index}"] = key
        environment[f"GIT_CONFIG_VALUE_{index}"] = value
    return environment


def _reviewed_source_package(
    source_root: Path,
    git: Path,
) -> tuple[str, dict[str, bytes], bytes]:
    """Derive exact source provenance; never accept an asserted commit ID."""
    source_root = _absolute_normalized(source_root, "reviewed source root")
    _open_and_close(source_root, "reviewed source root")
    git = _verify_git(git)
    environment = _reviewed_git_environment()
    top = _run_bounded(
        [os.fspath(git), "-C", os.fspath(source_root), "rev-parse", "--show-toplevel"],
        environment=environment,
        max_bytes=4096,
    )
    if top.returncode != 0 or top.stdout.decode("utf-8", "strict").strip() != os.fspath(
        source_root
    ):
        raise VerificationError("reviewed source must be the exact Git top-level")
    head = _run_bounded(
        [os.fspath(git), "-C", os.fspath(source_root), "rev-parse", "--verify", "HEAD^{commit}"],
        environment=environment,
        max_bytes=4096,
    )
    try:
        commit = head.stdout.decode("ascii", "strict").strip()
    except UnicodeError as exc:
        raise VerificationError("reviewed source commit is invalid") from exc
    if head.returncode != 0 or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise VerificationError("reviewed source has no exact commit")
    status = _run_bounded(
        [
            os.fspath(git),
            "-C",
            os.fspath(source_root),
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "-z",
        ],
        environment=environment,
        max_bytes=_MAX_CONFIG_BYTES,
    )
    if status.returncode != 0:
        raise VerificationError("reviewed source worktree could not be audited")
    allowed_dirty = b"src/agentic_task/resources/toolchain-lock.json"
    for entry in (item for item in status.stdout.split(b"\0") if item):
        if len(entry) < 4 or entry[:2] not in {b" M", b"M ", b"MM"} or entry[3:] != allowed_dirty:
            raise VerificationError("reviewed source has changes beyond its embedded lock")

    tree = _run_bounded(
        [
            os.fspath(git),
            "-C",
            os.fspath(source_root),
            "ls-tree",
            "-r",
            "-z",
            "--full-tree",
            commit,
            "--",
            "src/agentic_task",
        ],
        environment=environment,
        max_bytes=_MAX_CONFIG_BYTES,
        timeout=30,
    )
    if tree.returncode != 0:
        raise VerificationError("reviewed source tree could not be read from its commit")
    source_files: dict[str, bytes] = {}
    total = 0
    for raw_entry in (entry for entry in tree.stdout.split(b"\0") if entry):
        metadata_bytes, separator, path_bytes = raw_entry.partition(b"\t")
        fields = metadata_bytes.split(b" ")
        if not separator or len(fields) != 3:
            raise VerificationError("reviewed source tree has an ambiguous entry")
        mode, object_type, object_id = fields
        try:
            source_path = path_bytes.decode("utf-8", "strict")
            object_text = object_id.decode("ascii", "strict")
        except UnicodeError as exc:
            raise VerificationError("reviewed source tree path is not canonical UTF-8") from exc
        relative = PurePosixPath(source_path)
        if (
            mode != b"100644"
            or object_type != b"blob"
            or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", object_text) is None
            or relative.is_absolute()
            or ".." in relative.parts
            or "\\" in source_path
            or any(ord(character) < 32 for character in source_path)
            or not source_path.startswith("src/agentic_task/")
        ):
            raise VerificationError("reviewed source tree contains an unsafe mode, type, or path")
        key = source_path.removeprefix("src/")
        if key in source_files:
            raise VerificationError("reviewed source tree contains a duplicate path")
        blob = _run_bounded(
            [
                os.fspath(git),
                "-C",
                os.fspath(source_root),
                "cat-file",
                "blob",
                object_text,
            ],
            environment=environment,
            max_bytes=_MAX_RUNTIME_FILE_BYTES,
            timeout=30,
        )
        if blob.returncode != 0:
            raise VerificationError("reviewed source blob could not be read")
        total += len(blob.stdout)
        if total > _MAX_WHEEL_BYTES:
            raise VerificationError("reviewed source package is too large")
        source_files[key] = blob.stdout
    if not source_files:
        raise VerificationError("reviewed source package is empty")

    uv_result = _run_bounded(
        [os.fspath(git), "-C", os.fspath(source_root), "show", f"{commit}:uv.lock"],
        environment=environment,
        max_bytes=16 * 1024 * 1024,
    )
    if uv_result.returncode != 0:
        raise VerificationError("reviewed source commit has no uv.lock")
    return commit, source_files, uv_result.stdout


def _reviewed_source_file(
    source_root: Path,
    git: Path,
    commit: str,
    relative_path: str,
    *,
    label: str,
    max_bytes: int,
) -> bytes:
    """Read one regular committed input and require the worktree copy to match."""
    relative = PurePosixPath(relative_path)
    if (
        relative.is_absolute()
        or relative.as_posix() != relative_path
        or ".." in relative.parts
        or "\\" in relative_path
    ):
        raise VerificationError(f"{label} path is not canonical")
    result = _run_bounded(
        [os.fspath(git), "-C", os.fspath(source_root), "show", f"{commit}:{relative_path}"],
        environment=_reviewed_git_environment(),
        max_bytes=max_bytes,
        timeout=30,
    )
    if result.returncode != 0:
        raise VerificationError(f"reviewed source commit has no {label}")
    working = _read_external_file(source_root / relative, label, max_bytes)
    if working != result.stdout:
        raise VerificationError(f"{label} differs from the exact reviewed source commit")
    return result.stdout


def _reviewed_source_tree(
    source_root: Path,
    git: Path,
    commit: str,
) -> dict[str, tuple[bytes, bool]]:
    """Read one complete committed build tree without consulting worktree files."""

    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise VerificationError("reviewed release source commit is invalid")
    environment = _reviewed_git_environment()
    tree = _run_bounded(
        [
            os.fspath(git),
            "-C",
            os.fspath(source_root),
            "ls-tree",
            "-r",
            "-z",
            "--full-tree",
            commit,
        ],
        environment=environment,
        max_bytes=16 * 1024 * 1024,
        timeout=30,
    )
    if tree.returncode != 0:
        raise VerificationError("reviewed release source tree could not be read")

    files: dict[str, tuple[bytes, bool]] = {}
    total = 0
    for raw_entry in (entry for entry in tree.stdout.split(b"\0") if entry):
        metadata_bytes, separator, path_bytes = raw_entry.partition(b"\t")
        fields = metadata_bytes.split(b" ")
        if not separator or len(fields) != 3:
            raise VerificationError("reviewed release source tree has an ambiguous entry")
        mode, object_type, object_id = fields
        try:
            source_path = path_bytes.decode("utf-8", "strict")
            object_text = object_id.decode("ascii", "strict")
        except UnicodeError as exc:
            raise VerificationError(
                "reviewed release source path is not canonical UTF-8"
            ) from exc
        relative = PurePosixPath(source_path)
        if (
            mode not in {b"100644", b"100755"}
            or object_type != b"blob"
            or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", object_text) is None
            or relative.is_absolute()
            or relative.as_posix() != source_path
            or ".." in relative.parts
            or "\\" in source_path
            or any(ord(character) < 32 for character in source_path)
            or relative.parts[:1] == (".git",)
            or source_path in files
        ):
            raise VerificationError(
                "reviewed release source tree contains an unsafe mode, type, or path"
            )
        if len(files) >= _MAX_RELEASE_SOURCE_FILES:
            raise VerificationError("reviewed release source tree has too many files")
        blob = _run_bounded(
            [
                os.fspath(git),
                "-C",
                os.fspath(source_root),
                "cat-file",
                "blob",
                object_text,
            ],
            environment=environment,
            max_bytes=_MAX_RUNTIME_FILE_BYTES,
            timeout=30,
        )
        if blob.returncode != 0:
            raise VerificationError("reviewed release source blob could not be read")
        total += len(blob.stdout)
        if total > _MAX_RELEASE_SOURCE_BYTES:
            raise VerificationError("reviewed release source tree is too large")
        files[source_path] = (blob.stdout, mode == b"100755")

    required = {
        BUILD_CONSTRAINTS,
        "pyproject.toml",
        "uv.lock",
        "src/agentic_task/verified_toolchain.py",
        f"src/{EMBEDDED_LOCK}",
    }
    if not required.issubset(files):
        raise VerificationError("reviewed release source tree is incomplete")
    return files


def _materialize_private_source_tree(
    path: Path,
    files: dict[str, tuple[bytes, bool]],
) -> None:
    """Materialize reviewed Git blobs under a new owner-only build root."""

    path = _absolute_normalized(path, "reviewed release source snapshot")
    parent_fd = _open_directory_chain(path.parent, "release source snapshot parent")
    created = False
    try:
        parent = os.fstat(parent_fd)
        if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700:
            raise VerificationError(
                "release source snapshot parent must be current-owner mode 0700"
            )
        try:
            os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise VerificationError("release source snapshot must not already exist")
        os.mkdir(path.name, 0o700, dir_fd=parent_fd)
        created = True
        for relative_path in sorted(files):
            relative = PurePosixPath(relative_path)
            parent = path.joinpath(*relative.parts[:-1])
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            destination = parent / relative.name
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            flags |= getattr(os, "O_CLOEXEC", 0)
            mode = 0o755 if files[relative_path][1] else 0o644
            descriptor = os.open(destination, flags, mode)
            try:
                view = memoryview(files[relative_path][0])
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise VerificationError("could not write release source snapshot")
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except Exception:
        if created:
            shutil.rmtree(path, ignore_errors=True)
        raise
    finally:
        os.close(parent_fd)


def _write_generated_lock(path: Path, content: bytes) -> None:
    path = _absolute_normalized(path, "generated lock output")
    directory_fd = _open_directory_chain(path.parent, "generated lock output parent")
    temporary = f".{path.name}.{os.getpid()}.{hashlib.sha256(content).hexdigest()[:16]}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(temporary, flags, 0o644, dir_fd=directory_fd)
        try:
            view = memoryview(content)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise VerificationError("could not write generated lock")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        try:
            existing = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and (
            not stat.S_ISREG(existing.st_mode)
            or existing.st_uid != os.getuid()
            or existing.st_nlink != 1
            or stat.S_IMODE(existing.st_mode) & 0o022
        ):
            raise VerificationError("generated lock destination is unsafe")
        os.rename(temporary, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        os.close(directory_fd)


def _write_private_release_snapshot(path: Path, inputs: dict[str, bytes]) -> None:
    """Publish the exact validated install inputs below an owner-only directory.

    Release preparation validates mutable repository and staging inputs once,
    then invokes ``uv`` repeatedly.  Installing from this private byte snapshot
    closes the pathname race between validation and each installer open.
    """

    path = _absolute_normalized(path, "release input snapshot")
    if not inputs:
        raise VerificationError("release input snapshot is empty")
    for name, content in inputs.items():
        if Path(name).name != name or name in {"", ".", ".."} or not isinstance(content, bytes):
            raise VerificationError("release input snapshot has an unsafe entry")

    parent_fd = _open_directory_chain(path.parent, "release input snapshot parent")
    snapshot_fd = -1
    directory_created = False
    created: list[str] = []
    try:
        parent = os.fstat(parent_fd)
        if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700:
            raise VerificationError(
                "release input snapshot parent must be current-owner mode 0700"
            )
        try:
            os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise VerificationError("release input snapshot must not already exist")

        os.mkdir(path.name, 0o700, dir_fd=parent_fd)
        directory_created = True
        snapshot_fd = os.open(
            path.name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        marker = os.fstat(snapshot_fd)
        if marker.st_uid != os.getuid() or stat.S_IMODE(marker.st_mode) != 0o700:
            raise VerificationError("release input snapshot is not owner-only")
        _reject_fd_access_controls(snapshot_fd, path)

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        flags |= getattr(os, "O_CLOEXEC", 0)
        for name in sorted(inputs):
            descriptor = os.open(name, flags, 0o600, dir_fd=snapshot_fd)
            created.append(name)
            try:
                view = memoryview(inputs[name])
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise VerificationError("could not write release input snapshot")
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        os.fsync(snapshot_fd)
    except Exception:
        if snapshot_fd >= 0:
            for name in created:
                try:
                    os.unlink(name, dir_fd=snapshot_fd)
                except FileNotFoundError:
                    pass
            os.close(snapshot_fd)
            snapshot_fd = -1
        if directory_created:
            try:
                os.rmdir(path.name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        raise
    finally:
        if snapshot_fd >= 0:
            os.close(snapshot_fd)
        os.close(parent_fd)


def _publish_directory_noreplace(source: Path, destination: Path) -> None:
    """Atomically rename one owner-only directory without replacing a peer."""

    import ctypes

    source = _absolute_normalized(source, "profile publication staging root")
    destination = _absolute_normalized(destination, "profile publication output root")
    if source.parent != destination.parent or source == destination:
        raise VerificationError("profile publication paths must be distinct siblings")
    parent_fd = _open_directory_chain(source.parent, "profile publication parent")
    try:
        source_marker = os.stat(source.name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(source_marker.st_mode)
            or source_marker.st_uid != os.getuid()
            or stat.S_IMODE(source_marker.st_mode) != 0o700
        ):
            raise VerificationError("profile publication staging root is unsafe")
        source_fd = os.open(
            source.name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        try:
            opened = os.fstat(source_fd)
            if _mutable_directory_marker(opened) != _mutable_directory_marker(source_marker):
                raise VerificationError("profile publication staging root changed while opening")
            _reject_fd_access_controls(source_fd, source)
        finally:
            os.close(source_fd)
        try:
            os.stat(destination.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise VerificationError("profile publication output already exists")

        old_name = os.fsencode(source.name)
        new_name = os.fsencode(destination.name)
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "linux":
            rename = getattr(libc, "renameat2", None)
            flag = 1  # RENAME_NOREPLACE
        elif sys.platform == "darwin":
            rename = getattr(libc, "renameatx_np", None)
            flag = 0x00000004  # RENAME_EXCL
        else:
            rename = None
            flag = 0
        if rename is None:
            raise VerificationError("atomic no-replace directory publication is unavailable")
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        rename.restype = ctypes.c_int
        if rename(parent_fd, old_name, parent_fd, new_name, flag) != 0:
            error = ctypes.get_errno()
            if error in {errno.EEXIST, errno.ENOTEMPTY}:
                raise VerificationError("profile publication output appeared concurrently")
            raise OSError(error, os.strerror(error), os.fspath(destination))
        os.fsync(parent_fd)
        published = os.stat(destination.name, dir_fd=parent_fd, follow_symlinks=False)
        if _mutable_directory_marker(published) != _mutable_directory_marker(source_marker):
            raise VerificationError("profile publication identity changed during rename")
    finally:
        os.close(parent_fd)


def _repository_lock_snapshot(repo: Path, *, missing_ok: bool) -> tuple[bytes, str] | None:
    repo_fd = _open_directory_chain(repo, "repository")
    try:
        try:
            agents_marker = os.stat(".agents", dir_fd=repo_fd, follow_symlinks=False)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        if stat.S_ISLNK(agents_marker.st_mode):
            raise VerificationError("repository .agents directory must not be a symlink")
        _safe_directory(agents_marker, repo / ".agents")
        agents_fd = os.open(
            ".agents",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=repo_fd,
        )
        try:
            opened = os.fstat(agents_fd)
            if (opened.st_dev, opened.st_ino) != (agents_marker.st_dev, agents_marker.st_ino):
                raise VerificationError("repository .agents directory changed while opening")
            _reject_fd_access_controls(agents_fd, repo / ".agents")
            try:
                content = _read_regular_at(
                    agents_fd,
                    "toolchain-lock.json",
                    repo / ".agents/toolchain-lock.json",
                    max_bytes=_MAX_LOCK_BYTES,
                )
                marker = os.stat("toolchain-lock.json", dir_fd=agents_fd, follow_symlinks=False)
            except FileNotFoundError:
                if missing_ok:
                    return None
                raise
            return content, _config_marker(marker)
        finally:
            os.close(agents_fd)
    finally:
        os.close(repo_fd)


def _repository_lock(repo: Path) -> bytes:
    snapshot = _repository_lock_snapshot(repo, missing_ok=False)
    assert snapshot is not None
    return snapshot[0]


def _bootstrap_repository_lock(repo: Path) -> bytes | None:
    """Read an existing lock, permitting only its complete absence."""
    snapshot = _repository_lock_snapshot(repo, missing_ok=True)
    return None if snapshot is None else snapshot[0]


def _operator_receipt_bytes(
    trust_root: Path,
    release_lock: Path,
) -> tuple[bytes, tuple[bytes, str], str]:
    """Read a direct-child receipt under a descriptor-proven operator root."""
    trust_root = _absolute_normalized(trust_root, "operator trust root")
    release_lock = _absolute_normalized(release_lock, "detached release lock")
    if release_lock.parent != trust_root:
        raise VerificationError(
            "detached release lock must be a direct child of the operator trust root"
        )
    trust_root_identity = _directory_marker(trust_root)
    release_snapshot = _config_snapshot(trust_root, release_lock.name, optional=False)
    assert release_snapshot is not None
    return release_snapshot[0], release_snapshot, trust_root_identity


def _operator_release_receipt(
    trust_root: Path,
    release_lock: Path,
) -> tuple[bytes, dict[str, Any], tuple[bytes, str], str]:
    release_bytes, release_snapshot, trust_root_identity = _operator_receipt_bytes(
        trust_root, release_lock
    )
    lock = _load_lock(release_bytes)
    if release_bytes != _canonical_lock_bytes(lock):
        raise VerificationError("detached release lock is not in canonical form")
    return release_bytes, lock, release_snapshot, trust_root_identity


def _previous_release_receipt(
    trust_root: Path,
    release_lock: Path,
) -> tuple[bytes, tuple[bytes, str], str]:
    """Authenticate old receipt bytes as data, never as an executable contract.

    The replacement's authenticated source admits exact published digests.
    Historical profile matrices remain data; no old code or runtime is used.
    The replacement still goes through the complete current verifier.
    """
    content, snapshot, identity = _operator_receipt_bytes(trust_root, release_lock)
    if hashlib.sha256(content).hexdigest() not in _PUBLISHED_PREVIOUS_RECEIPTS:
        raise VerificationError("previous release receipt is not an admitted published receipt")
    return content, snapshot, identity


def _require_newer_release(previous_bytes: bytes, replacement: dict[str, Any]) -> None:
    previous = _load_lock_provenance(previous_bytes)
    versions = []
    for lock in (previous, replacement):
        version = lock["package"]["version"]
        if len(version) > 64 or re.fullmatch(
            r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version
        ) is None:
            raise VerificationError("published lock upgrade requires numeric release versions")
        versions.append(tuple(int(part) for part in version.split(".")))
    if versions[0] >= versions[1]:
        raise VerificationError("replacement release must be newer than the previous release")


def _require_previous_release_options(
    bootstrap: bool,
    trust_root: Path | None,
    release_lock: Path | None,
) -> None:
    if trust_root is None and release_lock is None:
        return
    if trust_root is None or release_lock is None:
        raise VerificationError("previous trust root and release lock are required together")
    if not bootstrap:
        raise VerificationError("previous release trust is allowed only for exact init --apply")


def _detached_release_lock(
    repo: Path,
    trust_root: Path,
    release_lock: Path,
    *,
    bootstrap: bool,
    legacy_bootstrap_lock: bytes,
    previous_release_bytes: bytes | None = None,
) -> tuple[
    bytes,
    dict[str, Any],
    tuple[bytes, str] | None,
    tuple[bytes, str],
    str,
]:
    """Authenticate repository metadata against an external release receipt."""
    release_bytes, lock, release_snapshot, trust_root_identity = _operator_release_receipt(
        trust_root, release_lock
    )
    _require_disjoint_trust_root(trust_root, repo)
    repository_snapshot = _repository_lock_snapshot(repo, missing_ok=True)
    if previous_release_bytes is not None:
        if not bootstrap:
            raise VerificationError("published lock upgrade requires exact init --apply")
        _require_newer_release(previous_release_bytes, lock)
        if repository_snapshot is None or repository_snapshot[0] not in {
            previous_release_bytes,
            release_bytes,
        }:
            raise VerificationError("repository lock differs from the previous release receipt")
    elif repository_snapshot is None:
        if not bootstrap:
            raise VerificationError(
                "repository lock may be absent only for an exact verified bootstrap"
            )
    elif repository_snapshot[0] != release_bytes:
        if not bootstrap:
            raise VerificationError(
                "repository lock differs from the detached operator release lock"
            )
        # One historical exception, byte-exact and bootstrap-only. The installer-v4
        # template fails two independent checks below: its runtime profiles predate
        # platform.compatibility_tag, so _load_lock rejects it, and it blanks
        # tools.docker.sha256, so _require_release_template rejects it. Comparing
        # the raw bytes first is what lets a repository bootstrapped by that
        # installer migrate at all. The comparand comes from the authenticated
        # operator package, never from the repository, so a single altered byte
        # falls through to the full contract below and is rejected. These bytes are
        # only ever hashed as the migration context lock, never parsed as a lock.
        if repository_snapshot[0] != legacy_bootstrap_lock:
            existing = _load_lock(repository_snapshot[0])
            if repository_snapshot[0] != _canonical_lock_bytes(existing):
                raise VerificationError("repository placeholder lock is not canonical")
            _require_release_template(existing)
    return (
        release_bytes,
        lock,
        repository_snapshot,
        release_snapshot,
        trust_root_identity,
    )


def _require_disjoint_trust_root(trust_root: Path, *untrusted_roots: Path) -> None:
    """Require a dedicated operator root with no repository path overlap."""
    trust_root = _absolute_normalized(trust_root, "operator trust root")
    trust_identity = _directory_marker(trust_root)
    for untrusted in untrusted_roots:
        untrusted = _absolute_normalized(untrusted, "untrusted repository root")
        untrusted_identity = _directory_marker(untrusted)
        try:
            trust_root.relative_to(untrusted)
            overlaps = True
        except ValueError:
            try:
                untrusted.relative_to(trust_root)
                overlaps = True
            except ValueError:
                overlaps = False
        if overlaps or trust_identity == untrusted_identity:
            raise VerificationError(
                "operator trust root must be disjoint from repository and Git storage"
            )


def _distribution_root(distribution: metadata.Distribution) -> Path:
    return Path(os.path.abspath(os.fspath(distribution.locate_file(""))))


def _canonical_distribution_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _runtime_profile_key() -> str:
    return f"{platform.system()}-{platform.machine()}-{sys.implementation.cache_tag}"


def _runtime_compatibility_tag() -> str:
    machine = platform.machine().lower().replace("-", "_")
    if platform.system() == "Darwin":
        match = re.fullmatch(r"macosx-([0-9]+)\.([0-9]+)-([a-z0-9_]+)", sysconfig.get_platform())
        if match is None or match.group(3) != machine:
            raise VerificationError("Darwin deployment target is not canonical")
        return f"macosx_{match.group(1)}_{match.group(2)}_{machine}"
    if platform.system() == "Linux":
        libc_name, libc_version = platform.libc_ver()
        match = re.fullmatch(r"([0-9]+)\.([0-9]+)", libc_version)
        if libc_name != "glibc" or match is None:
            raise VerificationError("Linux release runtime is not versioned glibc")
        return f"manylinux_{match.group(1)}_{match.group(2)}_{machine}"
    raise VerificationError("release platform has no compatibility tag")


def _runtime_profile(lock: dict[str, Any]) -> dict[str, Any]:
    key = _runtime_profile_key()
    try:
        return lock["runtime_profiles"][key]
    except KeyError as exc:
        raise VerificationError(f"unsupported verified runtime profile: {key}") from exc


def _install_profile(lock: dict[str, Any], name: str) -> dict[str, Any]:
    try:
        return _runtime_profile(lock)["install_profiles"][name]
    except KeyError as exc:
        raise VerificationError(f"unsupported verified install profile: {name}") from exc


def _profile_distributions(lock: dict[str, Any], install_profile: str) -> dict[str, Any]:
    runtime = _runtime_profile(lock)
    additional = _install_profile(lock, install_profile)["additional_distributions"]
    return {**runtime["distributions"], **additional}


def _distribution_relative_path(site_root: Path, value: str) -> str | None:
    if "\\" in value or not value:
        raise VerificationError("operator distribution contains an unsafe file path")
    raw = PurePosixPath(value)
    if raw.is_absolute():
        raise VerificationError("operator distribution contains an absolute file path")
    normalized = Path(os.path.normpath(os.fspath(site_root / Path(*raw.parts))))
    try:
        return normalized.relative_to(site_root).as_posix()
    except ValueError:
        # Console scripts live under venv/bin. They are never dispatched by
        # this launcher and are outside the Python import root.
        return None


def _record_hash_matches(content: bytes, algorithm: str, expected: str) -> bool:
    if algorithm != "sha256":
        return False
    actual = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
    return actual == expected


def _wheel_filename_tags(filename: str) -> set[str]:
    if not filename.endswith(".whl"):
        raise VerificationError("dependency artifact is not a wheel")
    parts = filename[:-4].rsplit("-", 3)
    if len(parts) != 4:
        raise VerificationError("dependency wheel filename is invalid")
    python_tags, abi_tags, platform_tags = parts[-3:]
    return {
        f"{python_tag}-{abi_tag}-{platform_tag}"
        for python_tag in python_tags.split(".")
        for abi_tag in abi_tags.split(".")
        for platform_tag in platform_tags.split(".")
    }


def _installed_wheel_tags(site_root: Path) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for distribution in metadata.distributions(path=[os.fspath(site_root)]):
        raw_name = distribution.metadata.get("Name")
        wheel_text = distribution.read_text("WHEEL")
        if not isinstance(raw_name, str) or not isinstance(wheel_text, str):
            raise VerificationError("installed dependency has no wheel tag metadata")
        tags = {
            line.removeprefix("Tag: ").strip()
            for line in wheel_text.splitlines()
            if line.startswith("Tag: ")
        }
        if not tags:
            raise VerificationError("installed dependency has no wheel tags")
        result[_canonical_distribution_name(raw_name)] = tags
    return result


def _generation_install_profile(
    runtime_profile: dict[str, Any],
    install_profile: str,
    site_root: Path,
    uv_artifacts: dict[tuple[str, str], dict[str, str]],
    installed_tags: dict[str, set[str]],
) -> dict[str, dict[str, Any]]:
    """Populate one profile's exact extra distribution set from its clean venv."""
    common = {
        _canonical_distribution_name(name): specification
        for name, specification in runtime_profile["distributions"].items()
    }
    installed: dict[str, str] = {}
    for distribution in metadata.distributions(path=[os.fspath(site_root)]):
        raw_name = distribution.metadata.get("Name")
        if not isinstance(raw_name, str) or not raw_name:
            raise VerificationError("generation environment contains an unnamed distribution")
        name = _canonical_distribution_name(raw_name)
        if name in installed:
            raise VerificationError(
                f"generation environment contains a duplicate distribution: {name}"
            )
        if not isinstance(distribution.version, str) or not distribution.version:
            raise VerificationError(
                f"generation environment contains an unversioned distribution: {name}"
            )
        installed[name] = distribution.version
    if not set(common).issubset(installed):
        raise VerificationError("generation environment is missing a common distribution")

    additional: dict[str, dict[str, Any]] = {}
    for name in sorted(set(installed) - set(common)):
        version = installed[name]
        locked = uv_artifacts.get((name, version), {})
        compatible = sorted(
            filename
            for filename in locked
            if _wheel_filename_tags(filename).intersection(installed_tags[name])
        )
        if len(compatible) != 1:
            raise VerificationError(
                f"generation dependency has no unique exact wheel artifact: {name}"
            )
        filename = compatible[0]
        additional[name] = {
            "artifact": {"filename": filename, "sha256": locked[filename]},
            "tree_sha256": "0" * 64,
            "version": version,
        }
    runtime_profile["install_profiles"][install_profile]["additional_distributions"] = additional
    combined = {**runtime_profile["distributions"], **additional}
    if not _INSTALL_PROFILE_REQUIRED_DISTRIBUTIONS[install_profile].issubset(combined):
        raise VerificationError(
            f"generation environment is incomplete for {install_profile} profile"
        )
    return combined


def _uv_wheel_artifacts(content: bytes) -> dict[tuple[str, str], dict[str, str]]:
    try:
        document = tomllib.loads(content.decode("utf-8", "strict"))
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise VerificationError("uv.lock is not valid canonical TOML") from exc
    artifacts: dict[tuple[str, str], dict[str, str]] = {}
    for package in document.get("package", []):
        if not isinstance(package, dict):
            raise VerificationError("uv.lock package entry is invalid")
        name = package.get("name")
        version = package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        wheels: dict[str, str] = {}
        for wheel in package.get("wheels", []):
            if not isinstance(wheel, dict):
                raise VerificationError("uv.lock wheel entry is invalid")
            url = wheel.get("url")
            digest = wheel.get("hash")
            if (
                not isinstance(url, str)
                or not isinstance(digest, str)
                or not digest.startswith("sha256:")
                or SHA256.fullmatch(digest.removeprefix("sha256:")) is None
            ):
                raise VerificationError("uv.lock wheel provenance is invalid")
            filename = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
            if filename in wheels:
                raise VerificationError("uv.lock contains a duplicate wheel artifact")
            wheels[filename] = digest.removeprefix("sha256:")
        artifacts[(_canonical_distribution_name(name), version)] = wheels
    return artifacts


def _verify_distributions(
    lock: dict[str, Any],
    site_root: Path,
    site_files: dict[str, bytes],
    *,
    installed_wheel: Path | None = None,
    install_profile: str = "coordination",
    verify_tree_digests: bool = True,
    verify_wheel_provenance: bool = True,
) -> dict[str, str]:
    """Bind every importable runtime byte to the reviewed distribution lock."""
    expected: dict[str, dict[str, Any]] = dict(_profile_distributions(lock, install_profile))
    expected = {_canonical_distribution_name(name): spec for name, spec in expected.items()}

    installed: dict[str, metadata.Distribution] = {}
    for distribution in metadata.distributions(path=[os.fspath(site_root)]):
        raw_name = distribution.metadata.get("Name")
        if not isinstance(raw_name, str) or not raw_name:
            raise VerificationError("operator runtime contains an unnamed distribution")
        name = _canonical_distribution_name(raw_name)
        if name in installed:
            raise VerificationError(f"operator runtime contains duplicate distribution: {name}")
        installed[name] = distribution
    if set(installed) != set(expected):
        missing = sorted(set(expected) - set(installed))
        extra = sorted(set(installed) - set(expected))
        detail = ", ".join(
            [*(f"missing={name}" for name in missing), *(f"extra={name}" for name in extra)]
        )
        raise VerificationError(f"operator runtime distribution set mismatch: {detail}")

    claimed: dict[str, str] = {}
    observed_digests: dict[str, str] = {}
    for name, spec in sorted(expected.items()):
        distribution = installed[name]
        if distribution.version != spec["version"] or _distribution_root(distribution) != site_root:
            raise VerificationError(f"operator runtime dependency mismatch: {name}")
        wheel_text = distribution.read_text("WHEEL")
        installed_tags = (
            {
                line.removeprefix("Tag: ").strip()
                for line in wheel_text.splitlines()
                if line.startswith("Tag: ")
            }
            if isinstance(wheel_text, str)
            else set()
        )
        if not installed_tags or not _wheel_filename_tags(
            spec["artifact"]["filename"]
        ).intersection(installed_tags):
            raise VerificationError(f"operator runtime wheel tag mismatch: {name}")
        paths = distribution.files
        if paths is None:
            raise VerificationError(f"operator runtime dependency has no RECORD inventory: {name}")
        inventory: dict[str, str] = {}
        for package_path in paths:
            relative = _distribution_relative_path(site_root, os.fspath(package_path))
            if relative is None:
                continue
            content = site_files.get(relative)
            if content is None:
                raise VerificationError(f"operator runtime dependency file is missing: {relative}")
            previous = claimed.setdefault(relative, name)
            if previous != name:
                raise VerificationError(
                    f"operator runtime file is claimed by multiple distributions: {relative}"
                )
            if package_path.size is not None and len(content) != package_path.size:
                raise VerificationError(f"operator runtime dependency size mismatch: {relative}")
            if package_path.hash is not None and not _record_hash_matches(
                content,
                package_path.hash.mode,
                package_path.hash.value,
            ):
                raise VerificationError(f"operator runtime dependency digest mismatch: {relative}")
            basename = PurePosixPath(relative).name
            if basename == "direct_url.json":
                if name != "multi-agentic":
                    raise VerificationError(
                        f"operator dependency has ambient direct provenance: {name}"
                    )
                try:
                    direct = json.loads(content)
                except (UnicodeError, json.JSONDecodeError) as exc:
                    raise VerificationError(
                        "operator package direct provenance is invalid"
                    ) from exc
                archive = direct.get("archive_info") if isinstance(direct, dict) else None
                hashes = archive.get("hashes") if isinstance(archive, dict) else None
                wheel = lock["package"]["wheel"]
                url = direct.get("url") if isinstance(direct, dict) else None
                split_url = urllib.parse.urlsplit(url) if isinstance(url, str) else None
                wheel_path = (
                    Path(urllib.parse.unquote(split_url.path)) if split_url is not None else None
                )
                if (
                    (verify_wheel_provenance and wheel["sha256"] == "0" * 64)
                    or not isinstance(url, str)
                    or not isinstance(archive, dict)
                    or split_url is None
                    or split_url.scheme != "file"
                    or split_url.netloc
                    or split_url.query
                    or wheel_path is None
                    or wheel_path.name != wheel["filename"]
                    or (
                        verify_wheel_provenance
                        and (
                            installed_wheel is None
                            or not _direct_wheel_url_matches(url, installed_wheel, wheel["sha256"])
                            or hashes not in (None, {}, {"sha256": wheel["sha256"]})
                        )
                    )
                ):
                    raise VerificationError(
                        "operator package was not installed from the exact reviewed wheel"
                    )
                continue
            if basename == "RECORD" and ".dist-info/" in relative:
                # RECORD contains location-dependent hashes for venv/bin entry
                # points. Every import-root byte is independently hashed below.
                continue
            if ".dist-info/" in relative and basename in {
                "INSTALLER",
                "REQUESTED",
                "uv_cache.json",
            }:
                # These record the local install command, not executable or
                # dependency payload bytes.  uv_cache.json contains only a
                # per-install timestamp for direct local wheels; direct_url
                # above carries the authenticated path+digest instead.
                continue
            if name == "multi-agentic" and relative == EMBEDDED_LOCK:
                # The detached raw-wheel SHA cannot be embedded in the wheel it
                # hashes. Equality of the embedded/repository contracts is
                # checked separately, and the package source-tree digest also
                # excludes this one lock file.
                continue
            inventory[relative] = hashlib.sha256(content).hexdigest()
        tree_digest = hashlib.sha256(
            json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        observed_digests[name] = tree_digest
        if verify_tree_digests and tree_digest != spec["tree_sha256"]:
            raise VerificationError(f"operator runtime dependency tree mismatch: {name}")

    unclaimed = sorted(set(site_files) - set(claimed))
    if unclaimed:
        raise VerificationError(f"unclaimed file in operator import root: {unclaimed[0]}")
    return observed_digests


def _direct_wheel_url_matches(url: str, wheel: Path, digest: str) -> bool:
    """Validate uv's PEP 508 file-URL provenance for the selected wheel."""
    split_url = urllib.parse.urlsplit(url)
    return (
        split_url.scheme == "file"
        and not split_url.netloc
        and not split_url.query
        and Path(urllib.parse.unquote(split_url.path)) == wheel
        and split_url.fragment == f"sha256={digest}"
    )


def _regular_file_sha256(path: Path, label: str, *, executable: bool = False) -> str:
    path = _absolute_normalized(path, label)
    parent_fd = _open_directory_chain(path.parent, f"{label} parent")
    try:
        content = _read_regular_at(
            parent_fd,
            path.name,
            path,
            executable=executable,
            max_bytes=_MAX_RUNTIME_FILE_BYTES,
            allow_root_hardlinks=True,
        )
    finally:
        os.close(parent_fd)
    return hashlib.sha256(content).hexdigest()


def _runtime_root_path(runtime_root: Path, relative_text: str, label: str) -> Path:
    relative = PurePosixPath(relative_text)
    selected = runtime_root.joinpath(*relative.parts)
    _absolute_normalized(selected, label)
    return selected


def _runtime_root_relative(runtime_root: Path, path: Path, label: str) -> str:
    try:
        relative = path.relative_to(runtime_root)
    except ValueError as exc:
        raise VerificationError(f"{label} is outside the operator runtime root") from exc
    value = PurePosixPath(*relative.parts).as_posix()
    if not value or value.startswith("../"):
        raise VerificationError(f"{label} has an invalid runtime-root path")
    return value


def _profile_tool(runtime_root: Path, specification: dict[str, str], label: str) -> Path:
    selected = _runtime_root_path(runtime_root, specification["relative_path"], label)
    executable = _verify_git(selected)
    if _regular_file_sha256(executable, label, executable=True) != specification["sha256"]:
        raise VerificationError(f"{label} differs from the reviewed runtime profile")
    return executable


def _profile_runtime_library(
    base_prefix: Path, expected_python: dict[str, Any]
) -> tuple[Path, tuple[bytes, str]]:
    relative = PurePosixPath(expected_python["runtime_library_relative_path"])
    runtime_library = base_prefix.joinpath(*relative.parts)
    snapshot = _config_snapshot(
        runtime_library.parent,
        runtime_library.name,
        optional=False,
        max_bytes=_MAX_RUNTIME_FILE_BYTES,
    )
    assert snapshot is not None
    if hashlib.sha256(snapshot[0]).hexdigest() != expected_python["runtime_library_sha256"]:
        raise VerificationError("base Python runtime library differs from the reviewed profile")
    return runtime_library, snapshot


def _generation_runtime_library(base_prefix: Path) -> tuple[str, str]:
    library_name = sysconfig.get_config_var("INSTSONAME")
    library_directory = sysconfig.get_config_var("LIBDIR")
    if (
        not isinstance(library_name, str)
        or not library_name
        or "/" in library_name
        or not isinstance(library_directory, str)
        or not library_directory
    ):
        raise VerificationError("generation Python has no canonical shared runtime library")
    configured = _absolute_normalized(
        Path(library_directory) / library_name, "generation Python runtime library"
    )
    try:
        runtime_library = _absolute_normalized(
            configured.resolve(strict=True), "generation Python runtime library"
        )
        relative = runtime_library.relative_to(base_prefix)
    except (OSError, ValueError) as exc:
        raise VerificationError(
            "generation Python runtime library is outside its canonical prefix"
        ) from exc
    relative_text = PurePosixPath(*relative.parts).as_posix()
    if not relative_text or relative_text.startswith("../"):
        raise VerificationError("generation Python runtime library path is invalid")
    return relative_text, _regular_file_sha256(runtime_library, "generation Python runtime library")


def _console_scripts(site_root: Path) -> dict[str, str]:
    scripts: dict[str, str] = {}
    reserved = re.compile(r"(?i)(python.*|pip.*|git|uv|shasum|sha256sum)")
    for distribution in metadata.distributions(path=[os.fspath(site_root)]):
        for entry_point in distribution.entry_points:
            if entry_point.group != "console_scripts":
                continue
            if (
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", entry_point.name) is None
                or reserved.fullmatch(entry_point.name)
                or re.fullmatch(
                    r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*",
                    entry_point.value,
                )
                is None
                or entry_point.name in scripts
            ):
                raise VerificationError("operator distribution has an unsafe console script")
            scripts[entry_point.name] = entry_point.value
    if {name: scripts.get(name) for name in _EXPECTED_CONSOLE_SCRIPTS} != (
        _EXPECTED_CONSOLE_SCRIPTS
    ):
        raise VerificationError("operator console scripts differ from the reviewed package")
    return scripts


def _console_script_bytes(prefix: Path, target: str) -> bytes:
    module_name, function_name = target.split(":", 1)
    # The reviewed uv provisioner emits console scripts against the copied
    # ``bin/python`` entry.  They are authenticated but never executed by the
    # verified workflow.
    interpreter = prefix / "bin" / "python"
    interpreter_text = os.fspath(interpreter)
    if "\n" in interpreter_text or "\r" in interpreter_text:
        raise VerificationError("operator console script path contains a line break")
    return (
        f"#!{interpreter_text}\n"
        "# -*- coding: utf-8 -*-\n"
        "import sys\n"
        f"from {module_name} import {function_name}\n"
        'if __name__ == "__main__":\n'
        '    if sys.argv[0].endswith("-script.pyw"):\n'
        "        sys.argv[0] = sys.argv[0][:-11]\n"
        '    elif sys.argv[0].endswith(".exe"):\n'
        "        sys.argv[0] = sys.argv[0][:-4]\n"
        f"    sys.exit({function_name}())\n"
    ).encode()


def _smoke_install_profile(lock: dict[str, Any], name: str, site_root: Path) -> None:
    """Import every enabled tool and lazy dependency from the verified site root."""
    profile = _install_profile(lock, name)
    modules = [
        _EXPECTED_CONSOLE_SCRIPTS[entrypoint].split(":", 1)[0]
        for entrypoint in profile["entrypoints"]
    ]
    modules.extend(_INSTALL_PROFILE_IMPORT_PROBES[name])
    site_text = os.fspath(site_root)
    sys.path.insert(0, site_text)
    try:
        for module_name in modules:
            module = importlib.import_module(module_name)
            module_file = getattr(module, "__file__", None)
            if not isinstance(module_file, str):
                raise VerificationError(
                    f"install profile import has no concrete origin: {module_name}"
                )
            origin = _absolute_normalized(
                Path(module_file), f"install profile import {module_name}"
            )
            try:
                origin.relative_to(site_root)
            except ValueError as exc:
                raise VerificationError(
                    f"install profile import escaped the verified site root: {module_name}"
                ) from exc
    except (ImportError, OSError) as exc:
        raise VerificationError(f"install profile import smoke failed: {name}") from exc
    finally:
        try:
            sys.path.remove(site_text)
        except ValueError:  # pragma: no cover - defensive mutation boundary
            pass


def _verify_operator_bin(
    prefix: Path,
    site_root: Path,
    expected_python: dict[str, Any],
    base_digest: str,
    *,
    script_prefix: Path | None = None,
) -> None:
    bin_root = prefix / "bin"
    bin_fd = _open_directory_chain(bin_root, "operator venv bin")
    interpreters = set(expected_python["venv_python_names"])
    scripts = _console_scripts(site_root)
    expected = interpreters | set(scripts)
    expected_script_prefix = prefix if script_prefix is None else _absolute_normalized(
        script_prefix, "published operator prefix"
    )
    try:
        observed = set(os.listdir(bin_fd))
        if observed != expected:
            unexpected = sorted(observed - expected)
            missing = sorted(expected - observed)
            detail = unexpected[0] if unexpected else missing[0]
            raise VerificationError(f"operator venv bin inventory differs: {detail}")
        for name in sorted(observed):
            content = _read_regular_at(
                bin_fd,
                name,
                bin_root / name,
                executable=True,
                max_bytes=_MAX_RUNTIME_FILE_BYTES,
            )
            if name in interpreters:
                if hashlib.sha256(content).hexdigest() != base_digest:
                    raise VerificationError(
                        "operator venv interpreter copy differs from base Python"
                    )
                continue
            if content != _console_script_bytes(expected_script_prefix, scripts[name]):
                raise VerificationError(f"operator console script differs: {name}")
    finally:
        os.close(bin_fd)


def _replace_private_console_script(
    directory_fd: int,
    name: str,
    display: Path,
    expected: bytes,
    replacement: bytes,
) -> None:
    """Atomically retarget one already-verified private console script."""

    before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if _read_regular_at(
        directory_fd,
        name,
        display,
        executable=True,
        max_bytes=_MAX_RUNTIME_FILE_BYTES,
    ) != expected:
        raise VerificationError(f"operator console script changed before retarget: {name}")
    if _config_marker(before) != _config_marker(
        os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    ):
        raise VerificationError(f"operator console script raced before retarget: {name}")

    temporary = f".{name}.{os.getpid()}.{hashlib.sha256(replacement).hexdigest()[:16]}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(temporary, flags, 0o700, dir_fd=directory_fd)
        try:
            os.fchmod(descriptor, 0o700)
            view = memoryview(replacement)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise VerificationError("could not retarget operator console script")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if _config_marker(before) != _config_marker(
            os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        ):
            raise VerificationError(f"operator console script raced during retarget: {name}")
        os.rename(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
        if _read_regular_at(
            directory_fd,
            name,
            display,
            executable=True,
            max_bytes=_MAX_RUNTIME_FILE_BYTES,
        ) != replacement:
            raise VerificationError(f"operator console script retarget failed: {name}")
    finally:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass


def _retarget_operator_bin(
    prefix: Path,
    published_prefix: Path,
    site_root: Path,
    expected_python: dict[str, Any],
    base_digest: str,
) -> None:
    """Bind private console scripts to the post-rename profile path."""

    prefix = _absolute_normalized(prefix, "staged operator prefix")
    published_prefix = _absolute_normalized(published_prefix, "published operator prefix")
    _verify_operator_bin(prefix, site_root, expected_python, base_digest)
    scripts = _console_scripts(site_root)
    bin_root = prefix / "bin"
    bin_fd = _open_directory_chain(bin_root, "operator venv bin")
    try:
        for name, target in sorted(scripts.items()):
            _replace_private_console_script(
                bin_fd,
                name,
                bin_root / name,
                _console_script_bytes(prefix, target),
                _console_script_bytes(published_prefix, target),
            )
    finally:
        os.close(bin_fd)
    _verify_operator_bin(
        prefix,
        site_root,
        expected_python,
        base_digest,
        script_prefix=published_prefix,
    )


def _retarget_profile_output(staging_root: Path, output_root: Path) -> None:
    """Retarget all profile scripts immediately before atomic publication."""

    staging_root = _absolute_normalized(staging_root, "profile publication staging root")
    output_root = _absolute_normalized(output_root, "profile publication output root")
    if staging_root.parent != output_root.parent or staging_root == output_root:
        raise VerificationError("profile publication paths must be distinct siblings")
    base_executable = _absolute_normalized(Path(sys.executable), "generation base Python")
    base_digest = _regular_file_sha256(
        base_executable, "generation base Python", executable=True
    )
    for profile in sorted(_INSTALL_PROFILE_EXTRAS):
        prefix = staging_root / profile
        site_root = (
            prefix
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        expected_python = {
            "venv_python_names": _generation_venv_python_names(prefix, base_digest)
        }
        _retarget_pyvenv_config(prefix, output_root / profile, base_executable)
        _retarget_operator_bin(
            prefix,
            output_root / profile,
            site_root,
            expected_python,
            base_digest,
        )


def _generation_venv_python_names(prefix: Path, base_digest: str) -> list[str]:
    bin_root = prefix / "bin"
    bin_fd = _open_directory_chain(bin_root, "generation venv bin")
    expected = [
        "python",
        f"python{sys.version_info.major}",
        f"python{sys.version_info.major}.{sys.version_info.minor}",
    ]
    try:
        for name in expected:
            content = _read_regular_at(
                bin_fd,
                name,
                bin_root / name,
                executable=True,
                max_bytes=_MAX_RUNTIME_FILE_BYTES,
            )
            if hashlib.sha256(content).hexdigest() != base_digest:
                raise VerificationError(
                    f"generation venv interpreter differs from base Python: {name}"
                )
    finally:
        os.close(bin_fd)
    return expected


def _verified_pyvenv_snapshot(
    prefix: Path,
    base_executable: Path,
    *,
    command_prefix: Path | None = None,
) -> tuple[bytes, str]:
    snapshot = _config_snapshot(prefix, "pyvenv.cfg", optional=False)
    assert snapshot is not None
    try:
        text = snapshot[0].decode("utf-8", "strict")
    except UnicodeError as exc:
        raise VerificationError("operator pyvenv.cfg is not UTF-8") from exc
    entries: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, raw_value = line.partition("=")
        normalized = key.strip().lower()
        value = raw_value.strip()
        if not separator or not normalized or normalized in entries:
            raise VerificationError("operator pyvenv.cfg has an ambiguous shape")
        entries[normalized] = value
    if set(entries) != {
        "command",
        "executable",
        "home",
        "include-system-site-packages",
        "version",
    }:
        raise VerificationError("operator pyvenv.cfg has unexpected keys")
    if entries["include-system-site-packages"].lower() != "false":
        raise VerificationError("operator pyvenv.cfg enables system site-packages")
    if entries["version"] != platform.python_version():
        raise VerificationError("operator pyvenv.cfg names a different Python version")

    configured_executable = _absolute_normalized(
        Path(entries["executable"]), "pyvenv.cfg executable"
    )
    if (
        _validate_executable_chain(configured_executable, "pyvenv.cfg executable")
        != base_executable
    ):
        raise VerificationError("operator pyvenv.cfg executable differs from the base Python")
    home = _absolute_normalized(Path(entries["home"]), "pyvenv.cfg home")
    home_candidates = {
        home / base_executable.name,
        home / f"python{sys.version_info.major}.{sys.version_info.minor}",
        home / f"python{sys.version_info.major}",
    }
    if not any(
        candidate.exists() and candidate.resolve(strict=True) == base_executable
        for candidate in home_candidates
    ):
        raise VerificationError("operator pyvenv.cfg home does not resolve to the base Python")

    try:
        command = shlex.split(entries["command"])
    except ValueError as exc:
        raise VerificationError("operator pyvenv.cfg command is malformed") from exc
    expected_prefix = (
        prefix
        if command_prefix is None
        else _absolute_normalized(command_prefix, "published operator prefix")
    )
    if (
        len(command) < 6
        or "-m" not in command
        or command[command.index("-m") + 1 : command.index("-m") + 2] != ["venv"]
        or "--copies" not in command
        or "--without-pip" not in command
        or Path(command[-1]) != expected_prefix
        or not Path(command[0]).exists()
        or Path(command[0]).resolve(strict=True) != base_executable
    ):
        raise VerificationError(
            "operator pyvenv.cfg does not record the reviewed --copies --without-pip build"
        )
    return snapshot


def _retarget_pyvenv_config(
    prefix: Path,
    published_prefix: Path,
    base_executable: Path,
) -> None:
    """Bind the reviewed venv creation record to its post-rename path."""

    prefix = _absolute_normalized(prefix, "staged operator prefix")
    published_prefix = _absolute_normalized(published_prefix, "published operator prefix")
    if any(character in os.fspath(published_prefix) for character in "\r\n"):
        raise VerificationError("published operator prefix contains a line break")
    snapshot = _verified_pyvenv_snapshot(prefix, base_executable)
    try:
        text = snapshot[0].decode("utf-8", "strict")
    except UnicodeError as exc:  # pragma: no cover - already checked above
        raise VerificationError("operator pyvenv.cfg is not UTF-8") from exc

    lines = text.splitlines()
    command_indexes = [
        index
        for index, line in enumerate(lines)
        if line.partition("=")[0].strip().lower() == "command"
    ]
    if len(command_indexes) != 1:
        raise VerificationError("operator pyvenv.cfg has an ambiguous command")
    index = command_indexes[0]
    try:
        command = shlex.split(lines[index].partition("=")[2].strip())
    except ValueError as exc:  # pragma: no cover - already checked above
        raise VerificationError("operator pyvenv.cfg command is malformed") from exc
    command[-1] = os.fspath(published_prefix)
    lines[index] = f"command = {shlex.join(command)}"
    replacement = "\n".join(lines).encode()
    if snapshot[0].endswith(b"\n"):
        replacement += b"\n"

    directory_fd = _open_directory_chain(prefix, "staged operator prefix")
    temporary = f".pyvenv.cfg.{os.getpid()}.{hashlib.sha256(replacement).hexdigest()[:16]}.tmp"
    try:
        before = os.stat("pyvenv.cfg", dir_fd=directory_fd, follow_symlinks=False)
        if (
            _read_regular_at(
                directory_fd,
                "pyvenv.cfg",
                prefix / "pyvenv.cfg",
                max_bytes=_MAX_CONFIG_BYTES,
            )
            != snapshot[0]
        ):
            raise VerificationError("operator pyvenv.cfg changed before retarget")
        if _config_marker(before) != _config_marker(
            os.stat("pyvenv.cfg", dir_fd=directory_fd, follow_symlinks=False)
        ):
            raise VerificationError("operator pyvenv.cfg raced before retarget")

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        flags |= getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(temporary, flags, 0o600, dir_fd=directory_fd)
        try:
            os.fchmod(descriptor, 0o600)
            view = memoryview(replacement)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise VerificationError("could not retarget operator pyvenv.cfg")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if _config_marker(before) != _config_marker(
            os.stat("pyvenv.cfg", dir_fd=directory_fd, follow_symlinks=False)
        ):
            raise VerificationError("operator pyvenv.cfg raced during retarget")
        os.rename(
            temporary,
            "pyvenv.cfg",
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
        )
        os.fsync(directory_fd)
        if (
            _read_regular_at(
                directory_fd,
                "pyvenv.cfg",
                prefix / "pyvenv.cfg",
                max_bytes=_MAX_CONFIG_BYTES,
            )
            != replacement
        ):
            raise VerificationError("operator pyvenv.cfg retarget failed")
    finally:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        os.close(directory_fd)

    _verified_pyvenv_snapshot(
        prefix,
        base_executable,
        command_prefix=published_prefix,
    )


def _verify_runtime(
    lock: dict[str, Any],
    files: dict[str, bytes],
    package_root: Path,
    operator_prefix: Path,
    runtime_root: Path,
    wheel: Path,
    install_profile: str,
) -> tuple[Path, dict[str, str]]:
    problem = _verified_startup_problem()
    if problem is not None:
        raise VerificationError(problem)
    base_executable = _absolute_normalized(Path(sys.executable), "base Python executable")
    if _validate_executable_chain(base_executable, "base Python executable") != base_executable:
        raise VerificationError("base Python executable must use a canonical non-symlink path")
    configured_base_executable = _absolute_normalized(
        Path(getattr(sys, "_base_executable", "")), "configured base Python executable"
    )
    if configured_base_executable != base_executable:
        raise VerificationError("operator launcher is not the reviewed base Python")
    prefix = _absolute_normalized(operator_prefix, "operator virtual environment")
    if prefix == Path(sys.base_prefix):
        raise VerificationError("operator virtual environment must be separate from base Python")
    _open_and_close(prefix, "operator virtual environment")
    pyvenv_snapshot = _verified_pyvenv_snapshot(prefix, base_executable)

    runtime_profile = _runtime_profile(lock)
    expected_platform = runtime_profile["platform"]
    expected_python = runtime_profile["python"]
    runtime_root = _absolute_normalized(runtime_root, "operator runtime root")
    _open_and_close(runtime_root, "operator runtime root")
    if base_executable != _runtime_root_path(
        runtime_root,
        expected_python["base_executable_relative_path"],
        "profile base Python executable",
    ):
        raise VerificationError("base Python is outside the reviewed operator runtime root")
    if (
        platform.system() != expected_platform["system"]
        or platform.machine() != expected_platform["machine"]
        or sys.implementation.cache_tag != expected_platform["python_cache_tag"]
        or platform.python_implementation().lower() != expected_python["implementation"]
        or platform.python_version() != expected_python["version"]
    ):
        raise VerificationError("operator runtime platform is not in the reviewed support matrix")
    base_digest = _regular_file_sha256(base_executable, "base Python executable", executable=True)
    if base_digest != expected_python["base_executable_sha256"]:
        raise VerificationError("base Python executable differs from the reviewed runtime")

    base_prefix = _absolute_normalized(Path(sys.base_prefix), "base Python prefix")
    if base_executable.parent != base_prefix / "bin":
        raise VerificationError("base Python executable is outside its reviewed prefix")
    _open_and_close(base_prefix, "base Python prefix")
    stdlib_root = _absolute_normalized(Path(sysconfig.get_path("stdlib")), "base Python stdlib")
    try:
        stdlib_root.relative_to(base_prefix)
    except ValueError as exc:
        raise VerificationError("base Python stdlib is outside its reviewed prefix") from exc
    stdlib_zip = base_prefix / f"lib/python{sys.version_info.major}{sys.version_info.minor}.zip"
    stdlib_zip_snapshot = _config_snapshot(stdlib_zip.parent, stdlib_zip.name, optional=True)
    if stdlib_zip_snapshot is not None:
        raise VerificationError("base Python stdlib zip must remain absent")
    expected_sys_path = [
        os.fspath(stdlib_zip),
        os.fspath(stdlib_root),
        os.fspath(stdlib_root / "lib-dynload"),
    ]
    if sys.path != expected_sys_path:
        raise VerificationError(
            "operator Python startup import path differs from the reviewed runtime"
        )
    stdlib_files = _runtime_stdlib_files(stdlib_root)
    if (
        len(stdlib_files) != expected_python["stdlib_file_count"]
        or _tree_digest(stdlib_files) != expected_python["stdlib_tree_sha256"]
    ):
        raise VerificationError("base Python stdlib differs from the reviewed runtime")
    runtime_library, runtime_library_snapshot = _profile_runtime_library(
        base_prefix, expected_python
    )

    site_root = _absolute_normalized(
        prefix
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages",
        "site-packages",
    )
    expected_package = site_root / "agentic_task"
    if package_root != expected_package:
        raise VerificationError("verified_toolchain was not loaded from selected site-packages")
    site_files = _site_files(site_root)
    for relative in site_files:
        basename = PurePosixPath(relative).name.lower()
        if (
            relative.endswith(".pth")
            or basename.startswith("sitecustomize.")
            or basename.startswith("usercustomize.")
        ):
            raise VerificationError(f"operator import startup file is not allowed: {relative}")

    package_lock = files.get(EMBEDDED_LOCK)
    if package_lock is None:
        raise VerificationError("operator package is missing its embedded lock")
    if (
        len(files) - 1 != lock["package_file_count"]
        or _tree_digest(files) != lock["package_tree_sha256"]
    ):
        raise VerificationError("operator package tree differs from the reviewed digest")

    _verify_distributions(
        lock,
        site_root,
        site_files,
        installed_wheel=wheel,
        install_profile=install_profile,
    )
    _verify_operator_bin(prefix, site_root, expected_python, base_digest)
    _smoke_install_profile(lock, install_profile, site_root)
    bindings: dict[str, str] = {
        "AGENTIC_VERIFIED_BASE_PREFIX": os.fspath(base_prefix),
        "AGENTIC_VERIFIED_BASE_PREFIX_IDENTITY": _directory_marker(base_prefix),
        "AGENTIC_VERIFIED_STDLIB": os.fspath(stdlib_root),
        "AGENTIC_VERIFIED_STDLIB_IDENTITY": _directory_marker(stdlib_root),
        "AGENTIC_VERIFIED_RUNTIME_ROOT": os.fspath(runtime_root),
        "AGENTIC_VERIFIED_RUNTIME_ROOT_IDENTITY": _directory_marker(runtime_root),
    }
    _store_config_binding(
        bindings,
        "AGENTIC_VERIFIED_PYVENV",
        prefix / "pyvenv.cfg",
        pyvenv_snapshot,
    )
    _store_config_binding(
        bindings,
        "AGENTIC_VERIFIED_STDLIB_ZIP",
        stdlib_zip,
        None,
    )
    _store_config_binding(
        bindings,
        "AGENTIC_VERIFIED_RUNTIME_LIBRARY",
        runtime_library,
        runtime_library_snapshot,
        max_bytes=_MAX_RUNTIME_FILE_BYTES,
    )
    bindings["AGENTIC_VERIFIED_OPERATOR_PREFIX"] = os.fspath(prefix)
    bindings["AGENTIC_VERIFIED_OPERATOR_PREFIX_IDENTITY"] = _directory_marker(prefix)
    bindings["AGENTIC_VERIFIED_SITE_ROOT"] = os.fspath(site_root)
    bindings["AGENTIC_VERIFIED_SITE_ROOT_IDENTITY"] = _directory_marker(site_root)
    bindings["AGENTIC_VERIFIED_INSTALL_PROFILE"] = install_profile
    # The child executes the immutable reviewed base binary and inserts only
    # the verified operator site root. It never executes the venv interpreter.
    return base_executable, bindings


def _open_and_close(path: Path, label: str) -> None:
    descriptor = _open_directory_chain(path, label)
    os.close(descriptor)


def _validate_executable_chain(path: Path, label: str) -> Path:
    current = path
    seen: set[Path] = set()
    for _ in range(16):
        if current in seen:
            raise VerificationError(f"cyclic symlink in {label}")
        seen.add(current)
        parent_fd = _open_directory_chain(current.parent, f"{label} parent")
        try:
            marker = os.stat(current.name, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISLNK(marker.st_mode):
                if marker.st_uid not in {0, os.getuid()}:
                    raise VerificationError(f"unsafe symlink owner in {label}: {current}")
                target = Path(os.readlink(current.name, dir_fd=parent_fd))
                next_path = target if target.is_absolute() else current.parent / target
                current = Path(os.path.normpath(os.fspath(next_path)))
                continue
            _read_regular_at(
                parent_fd,
                current.name,
                current,
                executable=True,
                allow_root_hardlinks=True,
            )
            return current
        finally:
            os.close(parent_fd)
    raise VerificationError(f"too many symlink hops in {label}")


# Mirrors cli._require_agent_model exactly; the launcher is a stdlib bootstrap
# and cannot import the CLI. A forwarded `claim` or `complete` calls that check
# first, so a model the launcher dropped or would not accept exits the child
# before any remote read (#92 review finding).
_AGENT_MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/-]{0,63}")
_MODEL_FAMILY_RUNTIMES = {
    "claude": "claude",
    "opus": "claude",
    "sonnet": "claude",
    "haiku": "claude",
    "fable": "claude",
    "mythos": "claude",
    "gpt": "codex",
    "codex": "codex",
    "chatgpt": "codex",
    "mistral": "mistral",
    "mixtral": "mistral",
    "codestral": "mistral",
    "devstral": "mistral",
    "magistral": "mistral",
}


def _validate_agent_model(environment: dict[str, str]) -> None:
    """Carry AGENT_MODEL through the reviewed boundary only in the exact form the
    CLI accepts. Absent stays absent: the CLI rejects a claim or completion
    without it, and commands that never attribute a commit do not need it."""
    if "AGENT_MODEL" not in environment:
        return
    model = environment["AGENT_MODEL"].strip()
    if _AGENT_MODEL_PATTERN.fullmatch(model) is None:
        raise VerificationError(
            "AGENT_MODEL must name the exact running model "
            "(1-64 chars: letters, digits, space, . _ / -)"
        )
    runtime = environment.get("AGENT_RUNTIME", "")
    for token in re.split(r"[^a-z0-9]+", model.lower()):
        expected = _MODEL_FAMILY_RUNTIMES.get(token)
        if expected is not None and expected != runtime:
            raise VerificationError(
                f"AGENT_MODEL names a {expected} model family but AGENT_RUNTIME is "
                f"{runtime or 'unset'}"
            )
    environment["AGENT_MODEL"] = model


def _trusted_environment(
    repo: Path,
    git: Path,
    author_name: str,
    author_email: str,
) -> dict[str, str]:
    allowed = {
        "AGENT_CONTINUITY_HOME",
        "AGENT_ID",
        "AGENT_MODEL",
        "AGENT_RUNTIME",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
    }
    environment = {key: value for key, value in os.environ.items() if key in allowed}
    _validate_agent_model(environment)
    trusted_path = [git.parent, Path("/usr/bin"), Path("/bin")]
    environment["PATH"] = os.pathsep.join(dict.fromkeys(os.fspath(path) for path in trusted_path))
    environment["PYTHONNOUSERSITE"] = "1"
    environment["AGENTIC_GIT_EXECUTABLE"] = os.fspath(git)
    environment["AGENTIC_VERIFIED_MODE"] = "1"
    environment["AGENTIC_VERIFIED_HTTPS_ONLY"] = "1"
    repo_marker = repo.stat()
    environment["AGENTIC_VERIFIED_REPO"] = os.fspath(repo)
    environment["AGENTIC_VERIFIED_REPO_IDENTITY"] = f"{repo_marker.st_dev}:{repo_marker.st_ino}"
    environment["GIT_AUTHOR_NAME"] = author_name
    environment["GIT_AUTHOR_EMAIL"] = author_email
    environment["GIT_COMMITTER_NAME"] = author_name
    environment["GIT_COMMITTER_EMAIL"] = author_email
    environment["GIT_CONFIG_GLOBAL"] = "/dev/null"
    environment["GIT_CONFIG_SYSTEM"] = "/dev/null"
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_ATTR_NOSYSTEM"] = "1"
    environment["GIT_GRAFT_FILE"] = "/dev/null"
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    environment["GIT_TERMINAL_PROMPT"] = "0"
    config = [
        ("protocol.ext.allow", "never"),
        ("protocol.file.allow", "never"),
        ("protocol.git.allow", "never"),
        ("protocol.http.allow", "never"),
        ("protocol.ssh.allow", "never"),
        ("protocol.https.allow", "always"),
        ("core.hooksPath", "/dev/null"),
        ("core.attributesFile", "/dev/null"),
        ("core.fsmonitor", "false"),
        ("commit.gpgSign", "false"),
        ("tag.gpgSign", "false"),
        ("credential.helper", ""),
        ("http.sslVerify", "true"),
    ]
    environment["GIT_CONFIG_COUNT"] = str(len(config))
    for index, (key, value) in enumerate(config):
        environment[f"GIT_CONFIG_KEY_{index}"] = key
        environment[f"GIT_CONFIG_VALUE_{index}"] = value
    return environment


def _verify_git(git: Path) -> Path:
    git = _absolute_normalized(git, "trusted Git")
    resolved = _validate_executable_chain(git, "trusted Git")
    if resolved != git:
        raise VerificationError("trusted Git must name the resolved executable, not a symlink")
    return git


def _regular_identity(path: Path) -> str:
    marker = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(marker.st_mode):
        raise VerificationError(f"trusted executable changed type: {path}")
    return ":".join(
        str(value)
        for value in (
            marker.st_dev,
            marker.st_ino,
            stat.S_IMODE(marker.st_mode),
            marker.st_uid,
            marker.st_nlink,
            marker.st_size,
            marker.st_mtime_ns,
            marker.st_ctime_ns,
        )
    )


def _parse_git_config(
    git: Path,
    environment: dict[str, str],
    content: bytes,
    label: str,
) -> list[tuple[str, str]]:
    with tempfile.TemporaryFile() as config_file:
        config_file.write(content)
        config_file.flush()
        config_file.seek(0)
        result = _run_bounded(
            [
                os.fspath(git),
                "config",
                "--file",
                f"/dev/fd/{config_file.fileno()}",
                "--no-includes",
                "--null",
                "--list",
            ],
            environment=environment,
            max_bytes=_MAX_CONFIG_BYTES,
            pass_fds=(config_file.fileno(),),
        )
    if result.returncode != 0:
        raise VerificationError(f"repository {label} Git configuration could not be audited")
    try:
        entries = result.stdout.decode("utf-8").split("\0")
    except UnicodeDecodeError as exc:
        raise VerificationError(f"repository {label} Git configuration is not UTF-8") from exc
    parsed: list[tuple[str, str]] = []
    for entry in entries:
        if not entry:
            continue
        key, separator, value = entry.partition("\n")
        normalized = key.lower()
        if not separator or (
            normalized not in _SAFE_LOCAL_CONFIG
            and not any(pattern.fullmatch(normalized) for pattern in _SAFE_LOCAL_CONFIG_PATTERNS)
        ):
            raise VerificationError(f"unsupported repository-local Git setting: {key}")
        parsed.append((normalized, value))
    return parsed


def _config_marker(marker: os.stat_result) -> str:
    return ":".join(
        str(value)
        for value in (
            marker.st_dev,
            marker.st_ino,
            stat.S_IMODE(marker.st_mode),
            marker.st_uid,
            marker.st_nlink,
            marker.st_size,
            marker.st_mtime_ns,
            marker.st_ctime_ns,
        )
    )


def _config_snapshot(
    directory: Path,
    filename: str,
    *,
    optional: bool,
    max_bytes: int = _MAX_CONFIG_BYTES,
) -> tuple[bytes, str] | None:
    directory_fd = _open_directory_chain(directory, "Git configuration parent")
    try:
        try:
            before = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
            content = _read_regular_at(
                directory_fd,
                filename,
                directory / filename,
                max_bytes=max_bytes,
            )
            after = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            if optional:
                return None
            raise VerificationError(
                f"required Git configuration is missing: {directory / filename}"
            ) from None
        if _config_marker(before) != _config_marker(after):
            raise VerificationError(
                f"Git configuration changed while reading: {directory / filename}"
            )
        return content, _config_marker(after)
    finally:
        os.close(directory_fd)


def _store_config_binding(
    environment: dict[str, str],
    prefix: str,
    path: Path,
    snapshot: tuple[bytes, str] | None,
    *,
    max_bytes: int = _MAX_CONFIG_BYTES,
) -> None:
    environment[f"{prefix}_PATH"] = os.fspath(path)
    if snapshot is None:
        environment[f"{prefix}_STATE"] = "absent"
        return
    content, marker = snapshot
    environment[f"{prefix}_STATE"] = "present"
    environment[f"{prefix}_MARKER"] = marker
    environment[f"{prefix}_SHA256"] = hashlib.sha256(content).hexdigest()
    environment[f"{prefix}_MAX_BYTES"] = str(max_bytes)


def _governance_origin(value: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise VerificationError("governance service origin is invalid") from exc
    host = parsed.hostname
    if (
        parsed.scheme != "https"
        or not host
        or host != host.lower()
        or "." not in host
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise VerificationError("governance service requires a canonical HTTPS origin")
    canonical = f"https://{host}"
    if value.rstrip("/") != canonical:
        raise VerificationError("governance service origin is not canonical")
    return canonical


def _owner_secret_snapshot(path: Path, label: str = "governance token") -> tuple[bytes, str]:
    parent_fd = _open_directory_chain(path.parent, f"{label} parent")
    try:
        before = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_nlink != 1
        ):
            raise VerificationError(f"{label} must be owner-only mode 0600")
        content = _read_regular_at(
            parent_fd,
            path.name,
            path,
            max_bytes=64 * 1024,
        )
        after = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if _config_marker(before) != _config_marker(after):
            raise VerificationError(f"{label} changed while binding")
        if not content or b"\x00" in content or b"\r" in content:
            raise VerificationError(f"{label} file is invalid")
        return content, _config_marker(after)
    finally:
        os.close(parent_fd)


def _configure_governance_service(
    environment: dict[str, str],
    *,
    service_command: bool,
    trust_root: Path,
    runtime_root: Path,
    operator_prefix: Path,
    repo: Path,
    governance_url: str | None,
    credential_root: Path | None,
    origin_file: Path | None,
    token_file: Path | None,
) -> None:
    values_present = any(
        value is not None for value in (governance_url, credential_root, origin_file, token_file)
    )
    if not service_command:
        if values_present:
            raise VerificationError(
                "governance service credentials are allowed only for service commands"
            )
        return
    if (
        governance_url is None
        or credential_root is None
        or origin_file is None
        or token_file is None
    ):
        raise VerificationError(
            "service command requires exact governance URL, origin lock, and token file"
        )
    trust_root = _absolute_normalized(trust_root, "operator trust root")
    credential_root = _absolute_normalized(credential_root, "governance credential root")
    origin_file = _absolute_normalized(origin_file, "governance origin lock")
    token_file = _absolute_normalized(token_file, "governance token file")
    if (
        origin_file.parent != credential_root
        or token_file.parent != credential_root
        or origin_file == token_file
    ):
        raise VerificationError(
            "governance service files must be distinct credential-root children"
        )
    credential_fd = _open_directory_chain(credential_root, "governance credential root")
    try:
        credential_marker = os.fstat(credential_fd)
        if (
            credential_marker.st_uid != os.getuid()
            or stat.S_IMODE(credential_marker.st_mode) != 0o700
        ):
            raise VerificationError("governance credential root must be owner-only mode 0700")
        credential_identity = _mutable_directory_marker(credential_marker)
    finally:
        os.close(credential_fd)
    _require_disjoint_trust_root(
        credential_root,
        trust_root,
        runtime_root,
        operator_prefix,
        repo,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
    )
    origin_snapshot = _config_snapshot(
        credential_root, origin_file.name, optional=False, max_bytes=4096
    )
    assert origin_snapshot is not None
    try:
        locked_origin = origin_snapshot[0].decode("utf-8", "strict")
    except UnicodeError as exc:
        raise VerificationError("governance origin lock is not UTF-8") from exc
    origin = _governance_origin(governance_url)
    if locked_origin != f"{origin}\n":
        raise VerificationError("governance URL differs from its external origin lock")
    token_snapshot = _owner_secret_snapshot(token_file)
    _store_config_binding(
        environment,
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK",
        origin_file,
        origin_snapshot,
        max_bytes=4096,
    )
    _store_config_binding(
        environment,
        "AGENTIC_VERIFIED_GOVERNANCE_TOKEN",
        token_file,
        token_snapshot,
        max_bytes=64 * 1024,
    )
    environment["AGENTIC_VERIFIED_GOVERNANCE_ORIGIN"] = origin
    environment["AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT"] = os.fspath(credential_root)
    environment["AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT_IDENTITY"] = credential_identity
    environment["AGENTIC_GOVERNANCE_URL"] = origin
    environment["AGENTIC_GOVERNANCE_CREDENTIAL_ROOT"] = os.fspath(credential_root)
    environment["AGENTIC_GOVERNANCE_TOKEN_FILE"] = os.fspath(token_file)


# --- App-backed claim authority (docs/specs/app-backed-claim-authority.md §5) ---
#
# The coordination child is credential-free by construction, so a forwarded
# claim against a private HTTPS remote needs a token minted elsewhere. The
# launcher parent verifies a *second* installed prefix carrying the operator
# profile (hash-verified pyjwt/cryptography), runs the operator-profile entry
# point `agentic-claim-authority-mint` there over a private stdout pipe, hands
# the coordination child exactly the five AGENTIC_CLAIM_AUTHORITY_* values, and
# revokes the token in `finally`. The App private key never enters the child;
# `agentic-task` dispatch itself is unchanged.

_CLAIM_AUTHORITY_COMMANDS = frozenset({"abandon", "claim", "complete", "doctor", "list"})
_CLAIM_AUTHORITY_MINTING_COMMANDS = frozenset({"abandon", "claim", "complete", "list"})
# agentic_task.schema.MAX_ABANDON_REASON_CHARS; this launcher is stdlib-only.
_MAX_ABANDON_REASON_CHARS = 1000
_CLAIM_AUTHORITY_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_.~+/=-]{1,4096}")
_CLAIM_AUTHORITY_NODE_ID_PATTERN = re.compile(r"[A-Za-z0-9_=\-]{4,128}")
_CLAIM_AUTHORITY_REMOTE_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_CLAIM_AUTHORITY_REMOTE_URL_PATTERN = re.compile(
    r"https://github\.com/(?P<owner>[A-Za-z0-9_.-]{1,100})/(?P<repo>[A-Za-z0-9_.-]{1,100}?)(?:\.git)?/?"
)
_CLAIM_AUTHORITY_ENVIRONMENT_KEYS = (
    "AGENTIC_CLAIM_AUTHORITY_TOKEN",
    "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID",
    "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_NODE_ID",
    "AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT",
    "AGENTIC_CLAIM_AUTHORITY_APP_ID",
)
_CLAIM_AUTHORITY_MINT_MODULE = _EXPECTED_CONSOLE_SCRIPTS["agentic-claim-authority-mint"].split(
    ":", 1
)[0]
_MAX_CLAIM_AUTHORITY_ENVELOPE_BYTES = 16 * 1024
_MAX_OPERATOR_LAUNCHER_BYTES = 4 * 1024 * 1024
# The operator launcher's own interpreter flags. `_verify_runtime` refuses a
# startup that is not isolated, site-free, bytecode-free and pointed at the
# disabled pycache prefix, so these are not hygiene: without `-S` every real
# operator verify, mint and revoke fails its own startup check.
_OPERATOR_LAUNCHER_FLAGS = (
    "-I",
    "-S",
    "-B",
    "-X",
    f"pycache_prefix={_DISABLED_PYCACHE_PREFIX}",
)


def _verified_startup_problem() -> str | None:
    """The interpreter-startup invariant every verified runtime must satisfy.

    Kept as one callable so the flags a launcher actually passes can be tested
    against the very predicate the verifier enforces, instead of a test
    restating them and agreeing with itself.
    """
    if (
        not sys.flags.isolated
        or not sys.flags.no_site
        or not sys.dont_write_bytecode
        or sys.pycache_prefix != _DISABLED_PYCACHE_PREFIX
        or sys.prefix != sys.base_prefix
    ):
        return (
            "operator runtime must use the reviewed base Python with -I -S -B "
            "and the disabled verified pycache prefix"
        )
    return None
_MAX_INSTALLATION_TOKEN_LIFETIME_SECONDS = 61 * 60

# One bootstrap for every verified child: the coordination command, the mint
# step and the revoke step all start from the hash-verified site root with the
# reviewed repository lock pinned, never from ambient site-packages.
_CHILD_BOOTSTRAP_CODE = (
    "import base64,os,runpy,sys;"
    "sys.path.insert(0,sys.argv.pop(1));"
    "module=sys.argv.pop(1);"
    "lock=base64.b64decode(os.environ['AGENTIC_VERIFIED_TOOLCHAIN_LOCK_B64']);"
    "from agentic_task.verified_context import require_verified_repo,verified_dispatch;"
    "require_verified_repo(os.environ['AGENTIC_VERIFIED_REPO']);"
    "import agentic_task.installer as installer;"
    "original=installer._resource_bytes;"
    "installer._resource_bytes=lambda name: lock if name=='toolchain-lock.json' else original(name);"
    "\nwith verified_dispatch(module,sys.argv[1:]):\n"
    " runpy.run_module(module,run_name='__main__',alter_sys=True)"
)


class _ClaimAuthorityBinding(NamedTuple):
    app_id: int
    installation_id: int
    key_file: Path
    operator_prefix: Path
    repository_id: int
    owner: str
    repository: str
    mint: bool
    common_arguments: tuple[str, ...]


def _operator_launcher(operator_prefix: Path) -> Path:
    """This release's own launcher *inside* the operator prefix.

    ``verify()`` authenticates the runtime it was loaded from:
    ``_verify_runtime`` requires ``package_root`` — derived from this file's
    own ``__file__`` — to equal the selected prefix's
    ``site-packages/agentic_task``. A second, disjoint prefix therefore cannot
    be verified from this process at all; only its own copy of this file can
    do it. Requiring that copy to be byte-identical to the running one is what
    makes running it defensible: same release, same bytes, and it then
    authenticates the operator prefix against the same detached receipt this
    process already authenticated its own prefix against.
    """
    operator_prefix = _absolute_normalized(operator_prefix, "claim-authority operator prefix")
    site_root = (
        operator_prefix
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    script = _absolute_normalized(
        site_root / "agentic_task" / Path(__file__).name, "claim-authority operator launcher"
    )
    try:
        parent_fd = _open_directory_chain(script.parent, "claim-authority operator package")
    except (OSError, VerificationError) as exc:
        raise VerificationError(
            f"claim-authority operator prefix has no verified installation: {exc}"
        ) from None
    try:
        content = _read_regular_at(
            parent_fd, script.name, script, max_bytes=_MAX_OPERATOR_LAUNCHER_BYTES
        )
    except (OSError, VerificationError) as exc:
        raise VerificationError(
            f"claim-authority operator launcher is unreadable: {exc}"
        ) from None
    finally:
        os.close(parent_fd)
    # The comparand is the file already executing. Its own directory chain is
    # deliberately *not* re-audited: it is trusted because it is running, and
    # requiring a trusted chain for it would impose a filesystem layout that
    # has nothing to do with the property under test. The operator copy is the
    # untrusted side and is opened through the strict chain above.
    own_path = _absolute_normalized(Path(__file__).resolve(), "running verified launcher")
    own_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    own_fd = os.open(own_path, own_flags)
    try:
        own_marker = os.fstat(own_fd)
        if not stat.S_ISREG(own_marker.st_mode) or own_marker.st_size > _MAX_OPERATOR_LAUNCHER_BYTES:
            raise VerificationError("running verified launcher is not a bounded regular file")
        own_content = b""
        while chunk := os.read(own_fd, 1024 * 1024):
            own_content += chunk
            if len(own_content) > _MAX_OPERATOR_LAUNCHER_BYTES:
                raise VerificationError("running verified launcher is too large")
    finally:
        os.close(own_fd)
    if hashlib.sha256(content).hexdigest() != hashlib.sha256(own_content).hexdigest():
        raise VerificationError(
            "claim-authority operator prefix carries a different verified launcher; both "
            "prefixes must be installed from the same reviewed release"
        )
    return script


def _operator_launcher_environment() -> dict[str, str]:
    """A minimal environment for the operator launcher's own process."""
    environment = {
        key: os.environ[key]
        for key in ("HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
        if key in os.environ
    }
    environment["PATH"] = os.pathsep.join(("/usr/bin", "/bin"))
    environment["PYTHONNOUSERSITE"] = "1"
    return environment


def _run_operator_launcher(
    binding: _ClaimAuthorityBinding,
    operation: str,
    *extra: str,
    repo: Path,
    max_bytes: int,
    timeout: float,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[bytes]:
    """Run one claim-authority step in the operator prefix's own runtime."""
    script = _operator_launcher(binding.operator_prefix)
    command = [
        sys.executable,
        *_OPERATOR_LAUNCHER_FLAGS,
        os.fspath(script),
        "claim-authority",
        operation,
        *binding.common_arguments,
        *extra,
    ]
    return _run_bounded(
        command,
        cwd=repo,
        environment=_operator_launcher_environment(),
        max_bytes=max_bytes,
        timeout=timeout,
        pass_fds=pass_fds,
    )


def _claim_authority_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verified_toolchain.py claim-authority",
        description=(
            "Verify this operator prefix in its own runtime and, for mint and revoke, "
            "run the reviewed App step there. Never dispatched by a caller: the "
            "coordination launcher runs it with an inherited private pipe."
        ),
    )
    parser.add_argument("operation", choices=("verify", "mint", "revoke"))
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--operator-prefix", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--git", type=Path, required=True)
    parser.add_argument("--author-name", required=True)
    parser.add_argument("--author-email", required=True)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--trust-root", type=Path, required=True)
    parser.add_argument("--release-lock", type=Path, required=True)
    parser.add_argument("--app-id", type=int)
    parser.add_argument("--installation-id", type=int)
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--owner")
    parser.add_argument("--repository")
    parser.add_argument("--repository-id", type=int)
    parser.add_argument("--token-fd", type=int)
    return parser


def _claim_authority_operation(arguments: list[str]) -> int:
    """Operator-prefix side of the claim authority (docs/specs §5).

    This runs *in* the operator prefix, so ``verify()`` can authenticate it:
    the same provenance contract as any other launcher invocation, with the
    operator install profile. ``verify`` stops there — offline, no mint, no
    network — which is what ``doctor`` uses.
    """
    args = _claim_authority_parser().parse_args(arguments)
    try:
        lock, environment = verify(
            args.repo,
            args.operator_prefix,
            args.runtime_root,
            args.git,
            args.author_name,
            args.author_email,
            args.wheel,
            args.trust_root,
            args.release_lock,
            install_profile="operator",
        )
    except (OSError, UnicodeError, VerificationError) as exc:
        print(f"claim-authority operator runtime refused: {exc}", file=sys.stderr)
        return 1
    if args.operation == "verify":
        print(
            "claim-authority operator runtime verified: "
            f"multi-agentic {lock['package']['version']}; nothing minted"
        )
        return 0
    if args.operation == "mint":
        missing = [
            name
            for name, value in (
                ("--app-id", args.app_id),
                ("--installation-id", args.installation_id),
                ("--key-file", args.key_file),
                ("--owner", args.owner),
                ("--repository", args.repository),
                ("--repository-id", args.repository_id),
            )
            if value is None
        ]
        if missing:
            print(
                f"claim-authority mint is missing {', '.join(missing)}",
                file=sys.stderr,
            )
            return 1
        child = (
            "mint",
            "--app-id",
            str(args.app_id),
            "--installation-id",
            str(args.installation_id),
            "--key-file",
            os.fspath(args.key_file),
            "--owner",
            args.owner,
            "--repo",
            args.repository,
            "--repository-id",
            str(args.repository_id),
        )
        pass_fds: tuple[int, ...] = ()
        max_bytes = _MAX_CLAIM_AUTHORITY_ENVELOPE_BYTES
    else:
        if args.token_fd is None or args.token_fd < 0:
            print("claim-authority revoke requires --token-fd", file=sys.stderr)
            return 1
        child = ("revoke", "--token-fd", str(args.token_fd))
        pass_fds = (args.token_fd,)
        max_bytes = 4096
    environment["AGENTIC_VERIFIED_TOOLCHAIN_LOCK_B64"] = base64.b64encode(
        _canonical_lock_bytes(lock)
    ).decode()
    try:
        command = _verified_child_command(environment, _CLAIM_AUTHORITY_MINT_MODULE, *child)
        completed = _run_bounded(
            command,
            cwd=args.repo,
            environment=environment,
            max_bytes=max_bytes,
            timeout=60,
            pass_fds=pass_fds,
        )
    except (OSError, VerificationError) as exc:
        print(f"claim-authority {args.operation} refused: {exc}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(completed.stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(completed.stderr)
    return completed.returncode


def _claim_authority_remote_name(arguments: list[str]) -> str:
    """The child names its canonical remote with --remote; the parent reuses it.

    Every minting command has a strict grammar (tasks 0087, 0093, 0094), and
    the value comes from that same parser, so the remote minted for is the
    one the child acts on. The grammar also validates the remote's name.
    """
    name = _STRICT_GRAMMARS[arguments[0]](arguments).get("--remote")
    if name is None:
        raise VerificationError("claim-authority binding requires an explicit --remote")
    return name


def _claim_authority_repository(
    repo: Path, git: Path, environment: dict[str, str], remote: str
) -> tuple[str, str]:
    """Read owner/repo from the configured canonical remote, HTTPS github.com only."""
    result = _run_bounded(
        [
            os.fspath(git),
            "-C",
            os.fspath(repo),
            "config",
            "--local",
            "--no-includes",
            "--get",
            f"remote.{remote}.url",
        ],
        environment=environment,
        max_bytes=4096,
    )
    if result.returncode != 0:
        raise VerificationError(
            f"claim-authority binding requires a configured canonical remote: {remote}"
        )
    try:
        url = result.stdout.decode("utf-8", "strict").strip()
    except UnicodeError as exc:
        raise VerificationError("claim-authority remote URL is not UTF-8") from exc
    match = _CLAIM_AUTHORITY_REMOTE_URL_PATTERN.fullmatch(url)
    if match is None:
        raise VerificationError(
            "claim-authority binding requires a github.com HTTPS canonical remote"
        )
    owner, repository = match.group("owner"), match.group("repo")
    if owner in {".", ".."} or repository in {".", ".."}:
        raise VerificationError("claim-authority remote names an invalid repository")
    return owner, repository


def _configure_claim_authority(
    environment: dict[str, str],
    *,
    tool: str,
    arguments: list[str],
    service_command: bool,
    app_id: int | None,
    installation_id: int | None,
    key_file: Path | None,
    operator_prefix: Path | None,
    repository_id: int | None,
    trust_root: Path,
    runtime_root: Path,
    coordination_prefix: Path,
    repo: Path,
    git: Path,
    common_arguments: tuple[str, ...],
) -> _ClaimAuthorityBinding | None:
    """Validate the binding offline; everything here runs before any mint."""
    values = (app_id, installation_id, key_file, operator_prefix, repository_id)
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise VerificationError(
            "claim-authority binding requires --claim-authority-app-id, "
            "--claim-authority-installation-id, --claim-authority-key-file, "
            "--claim-authority-operator-prefix and --claim-authority-repository-id together"
        )
    command = arguments[0] if arguments else ""
    if tool != "agentic-task" or service_command or command not in _CLAIM_AUTHORITY_COMMANDS:
        raise VerificationError(
            "claim-authority binding is accepted only for agentic-task claim, complete, "
            "abandon, list and doctor"
        )
    for value, label in (
        (app_id, "app id"),
        (installation_id, "installation id"),
        (repository_id, "repository id"),
    ):
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise VerificationError(f"claim-authority {label} must be a positive integer")
    assert key_file is not None and operator_prefix is not None
    key_file = _absolute_normalized(key_file, "claim-authority key file")
    operator_prefix = _absolute_normalized(operator_prefix, "claim-authority operator prefix")
    coordination_prefix = _absolute_normalized(coordination_prefix, "operator prefix")
    if operator_prefix == coordination_prefix:
        raise VerificationError(
            "claim-authority operator prefix must be a separate operator-profile install"
        )
    credential_root = key_file.parent
    credential_fd = _open_directory_chain(credential_root, "claim-authority credential root")
    try:
        credential_marker = os.fstat(credential_fd)
        if (
            credential_marker.st_uid != os.getuid()
            or stat.S_IMODE(credential_marker.st_mode) != 0o700
        ):
            raise VerificationError("claim-authority credential root must be owner-only mode 0700")
    finally:
        os.close(credential_fd)
    _require_disjoint_trust_root(
        credential_root,
        trust_root,
        runtime_root,
        coordination_prefix,
        operator_prefix,
        repo,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
    )
    # Mode, ownership and single-link checks only; the bytes are not retained
    # here and never reach the coordination child.
    _owner_secret_snapshot(key_file, "claim-authority key")
    mint = command in _CLAIM_AUTHORITY_MINTING_COMMANDS
    owner = repository = ""
    if mint:
        remote = _claim_authority_remote_name(arguments)
        owner, repository = _claim_authority_repository(repo, git, environment, remote)
    binding = _ClaimAuthorityBinding(
        app_id=app_id,
        installation_id=installation_id,
        key_file=key_file,
        operator_prefix=operator_prefix,
        repository_id=repository_id,
        owner=owner,
        repository=repository,
        mint=mint,
        common_arguments=common_arguments,
    )
    if not mint:
        # doctor: prove the operator installation offline before claiming the
        # binding is verified. File checks alone accept an empty directory, so
        # the operator prefix is verified in its own runtime — no mint, no
        # network — and only a clean exit sets the marker.
        completed = _run_operator_launcher(
            binding, "verify", repo=repo, max_bytes=64 * 1024, timeout=120
        )
        if completed.returncode != 0:
            detail = completed.stderr.decode("utf-8", "replace").strip().splitlines()
            raise VerificationError(
                "claim-authority operator prefix is not a verified operator installation"
                + (f": {detail[-1]}" if detail else "")
            )
        environment["AGENTIC_CLAIM_AUTHORITY_BINDING"] = "verified-offline"
    return binding


def _verified_child_command(environment: dict[str, str], module: str, *arguments: str) -> list[str]:
    trusted_python = Path(environment["AGENTIC_VERIFIED_PYTHON"])
    if _regular_identity(trusted_python) != environment["AGENTIC_VERIFIED_PYTHON_IDENTITY"]:
        raise VerificationError("operator Python changed")
    return [
        os.fspath(trusted_python),
        "-I",
        "-S",
        "-B",
        "-X",
        f"pycache_prefix={_DISABLED_PYCACHE_PREFIX}",
        "-c",
        _CHILD_BOOTSTRAP_CODE,
        environment["AGENTIC_VERIFIED_SITE_ROOT"],
        module,
        *arguments,
    ]


def _claim_authority_now() -> float:
    return datetime.now(timezone.utc).timestamp()


def _parse_claim_authority_expiry(value: object, now: float) -> None:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise VerificationError("claim-authority envelope expiry is invalid")
    try:
        expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise VerificationError("claim-authority envelope expiry is invalid") from exc
    if expiry.tzinfo is None:
        raise VerificationError("claim-authority envelope expiry is invalid")
    epoch = expiry.astimezone(timezone.utc).timestamp()
    if not now < epoch <= now + _MAX_INSTALLATION_TOKEN_LIFETIME_SECONDS:
        raise VerificationError("claim-authority envelope expiry is outside the token lifetime")


def _mint_claim_authority(
    binding: _ClaimAuthorityBinding, *, repo: Path
) -> dict[str, str]:
    """Mint in the operator prefix's own runtime and validate its envelope.

    The operator prefix cannot be verified from this process, so the mint runs
    through that prefix's own launcher, which verifies it with the operator
    install profile before it signs anything.
    """
    completed = _run_operator_launcher(
        binding,
        "mint",
        "--app-id",
        str(binding.app_id),
        "--installation-id",
        str(binding.installation_id),
        "--key-file",
        os.fspath(binding.key_file),
        "--owner",
        binding.owner,
        "--repository",
        binding.repository,
        "--repository-id",
        str(binding.repository_id),
        repo=repo,
        max_bytes=_MAX_CLAIM_AUTHORITY_ENVELOPE_BYTES,
        timeout=180,
    )
    if completed.returncode != 0:
        # The mint module prints only refusal text and redacted error codes.
        detail = completed.stderr.decode("utf-8", "replace").strip().splitlines()
        raise VerificationError(
            "claim-authority mint failed" + (f": {detail[-1]}" if detail else "")
        )
    try:
        envelope = json.loads(completed.stdout)
    except ValueError as exc:
        raise VerificationError("claim-authority envelope is not JSON") from exc
    if not isinstance(envelope, dict) or set(envelope) != set(
        ("token", "repository_id", "repository_node_id", "app_id", "expires_at")
    ):
        raise VerificationError("claim-authority envelope has an unexpected shape")
    token = envelope["token"]
    if not isinstance(token, str) or _CLAIM_AUTHORITY_TOKEN_PATTERN.fullmatch(token) is None:
        raise VerificationError("claim-authority envelope token is invalid")
    if envelope["repository_id"] != binding.repository_id or type(envelope["repository_id"]) is not int:
        raise VerificationError("claim-authority envelope names another repository")
    if envelope["app_id"] != binding.app_id or type(envelope["app_id"]) is not int:
        raise VerificationError("claim-authority envelope names another App")
    node_id = envelope["repository_node_id"]
    if not isinstance(node_id, str) or _CLAIM_AUTHORITY_NODE_ID_PATTERN.fullmatch(node_id) is None:
        raise VerificationError("claim-authority envelope node id is invalid")
    _parse_claim_authority_expiry(envelope["expires_at"], _claim_authority_now())
    return {
        "AGENTIC_CLAIM_AUTHORITY_TOKEN": token,
        "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID": str(binding.repository_id),
        "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_NODE_ID": node_id,
        "AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT": envelope["expires_at"],
        "AGENTIC_CLAIM_AUTHORITY_APP_ID": str(binding.app_id),
    }


def _revoke_claim_authority(
    binding: _ClaimAuthorityBinding, token: str, *, repo: Path
) -> bool:
    """Revoke through the operator runtime; the token travels on a private pipe.

    The descriptor is inherited twice — by the operator launcher and by its
    verified child — so the token never appears in an argument list, in an
    environment, or on disk.
    """
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, token.encode("ascii") + b"\n")
        os.close(write_fd)
        write_fd = -1
        completed = _run_operator_launcher(
            binding,
            "revoke",
            "--token-fd",
            str(read_fd),
            repo=repo,
            max_bytes=4096,
            timeout=120,
            pass_fds=(read_fd,),
        )
    except (OSError, VerificationError):
        return False
    finally:
        for descriptor in (read_fd, write_fd):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
    return completed.returncode == 0


def _is_prewrite_dispatch(tool: str, arguments: list[str]) -> bool:
    return tool == "agentic-task" and arguments == ["governance", "pre-write-hook"]


def _configure_prewrite_binding(
    environment: dict[str, str],
    *,
    enabled: bool,
    active_binding_file: Path | None,
    session_id: str | None,
    task_id: str | None,
    fencing_token: int | None,
    repo: Path,
    trust_root: Path,
    runtime_root: Path,
    operator_prefix: Path,
) -> None:
    values_present = any(
        value is not None for value in (active_binding_file, session_id, task_id, fencing_token)
    )
    if not enabled:
        if values_present:
            raise VerificationError(
                "active-binding arguments are allowed only for the pre-write hook"
            )
        return
    if (
        active_binding_file is None
        or session_id is None
        or task_id is None
        or fencing_token is None
    ):
        raise VerificationError(
            "pre-write hook requires active binding, session, task, and fencing token"
        )
    for value, label in ((session_id, "session"), (task_id, "task")):
        if (
            len(value) > 254
            or value != value.strip()
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]*", value) is None
        ):
            raise VerificationError(f"pre-write hook {label} identifier is invalid")
    if fencing_token < 1:
        raise VerificationError("pre-write hook fencing token must be positive")

    active_binding_file = _absolute_normalized(active_binding_file, "governance active binding")
    binding_root = active_binding_file.parent
    root_fd = _open_directory_chain(binding_root, "governance active-binding root")
    try:
        root_marker = os.fstat(root_fd)
        if root_marker.st_uid != os.getuid() or stat.S_IMODE(root_marker.st_mode) != 0o700:
            raise VerificationError("governance active-binding root must be owner-only mode 0700")
        before = os.stat(active_binding_file.name, dir_fd=root_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_nlink != 1
        ):
            raise VerificationError("governance active binding must be owner-only mode 0600")
        content = _read_regular_at(
            root_fd,
            active_binding_file.name,
            active_binding_file,
            max_bytes=1024 * 1024,
        )
        after = os.stat(active_binding_file.name, dir_fd=root_fd, follow_symlinks=False)
        if _config_marker(before) != _config_marker(after):
            raise VerificationError("governance active binding changed while binding")
    finally:
        os.close(root_fd)
    try:
        decoded = json.loads(content)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise VerificationError("governance active binding is not valid JSON") from exc
    if not isinstance(decoded, dict) or decoded.get("repository_root") != os.fspath(repo):
        raise VerificationError("governance active binding names a different repository")
    _require_disjoint_trust_root(
        binding_root,
        repo,
        trust_root,
        runtime_root,
        operator_prefix,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT"]),
    )
    _store_config_binding(
        environment,
        "AGENTIC_VERIFIED_ACTIVE_BINDING",
        active_binding_file,
        (content, _config_marker(after)),
        max_bytes=1024 * 1024,
    )
    environment["AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE"] = os.fspath(active_binding_file)
    environment["AGENTIC_GOVERNANCE_SESSION_ID"] = session_id
    environment["AGENTIC_GOVERNANCE_TASK_ID"] = task_id
    environment["AGENTIC_GOVERNANCE_FENCING_TOKEN"] = str(fencing_token)


def _verify_policy_verifier_paths(
    arguments: list[str],
    *,
    trust_root: Path,
    repo: Path,
    runtime_root: Path,
    operator_prefix: Path,
    environment: dict[str, str],
) -> None:
    values = _policy_verifier_arguments(arguments, trust_root)
    trust_root = _absolute_normalized(trust_root, "policy verifier trust root")
    for option in ("--key-file", "--github-app-private-key-file"):
        selected = _absolute_normalized(Path(values[option]), option)
        if selected.parent != trust_root:
            raise VerificationError("policy verifier key must be a direct trust-root child")
    output_root = _absolute_normalized(Path(values["--output-root"]), "policy output root")
    _open_and_close(output_root, "policy output root")
    output = _absolute_normalized(Path(values["--output"]), "policy output")
    if output.parent != output_root:
        raise VerificationError("policy output must be a direct output-root child")
    _require_disjoint_trust_root(
        output_root,
        trust_root,
        repo,
        runtime_root,
        operator_prefix,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
    )


def _audit_local_git_config(repo: Path, git: Path, environment: dict[str, str]) -> None:
    """Audit and bind the same held config bytes; reject audit/bind swaps."""
    del repo  # paths were resolved and bound before this exact-byte audit
    common_path = Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]) / "config"
    worktree_path = Path(environment["AGENTIC_VERIFIED_GIT_DIR"]) / "config.worktree"
    common = _config_snapshot(common_path.parent, common_path.name, optional=False)
    assert common is not None
    local = _parse_git_config(git, environment, common[0], "common")
    for key, value in local:
        if re.fullmatch(r"remote\..+\.(?:url|pushurl)", key) and not re.fullmatch(
            r"https://[^\s]+", value
        ):
            raise VerificationError("repository remote URLs must use reviewed HTTPS transport")
    extension_values = [value.lower() for key, value in local if key == "extensions.worktreeconfig"]
    if len(extension_values) > 1 or any(
        value not in {"true", "false"} for value in extension_values
    ):
        raise VerificationError("extensions.worktreeConfig must be an unambiguous boolean")
    worktree = _config_snapshot(worktree_path.parent, worktree_path.name, optional=True)
    if extension_values == ["true"]:
        _parse_git_config(
            git, environment, worktree[0] if worktree is not None else b"", "worktree"
        )
    elif worktree is not None:
        raise VerificationError(
            "config.worktree exists while extensions.worktreeConfig is disabled"
        )
    if common != _config_snapshot(common_path.parent, common_path.name, optional=False):
        raise VerificationError("common Git configuration changed during audit")
    if worktree != _config_snapshot(worktree_path.parent, worktree_path.name, optional=True):
        raise VerificationError("worktree Git configuration changed during audit")
    _store_config_binding(environment, "AGENTIC_VERIFIED_COMMON_CONFIG", common_path, common)
    _store_config_binding(environment, "AGENTIC_VERIFIED_WORKTREE_CONFIG", worktree_path, worktree)


def _git_path(
    repo: Path,
    git: Path,
    environment: dict[str, str],
    argument: str,
    label: str,
) -> Path:
    result = _run_bounded(
        [
            os.fspath(git),
            "-C",
            os.fspath(repo),
            "rev-parse",
            "--path-format=absolute",
            argument,
        ],
        environment=environment,
        max_bytes=4096,
    )
    if result.returncode != 0:
        raise VerificationError(f"could not resolve repository {label}")
    try:
        output = result.stdout.decode("utf-8", "strict").strip()
    except UnicodeDecodeError as exc:
        raise VerificationError(f"repository {label} is not UTF-8") from exc
    path = _absolute_normalized(Path(output), label)
    descriptor = _open_directory_chain(path, label)
    os.close(descriptor)
    return path


def _directory_marker(path: Path) -> str:
    descriptor = _open_directory_chain(path, "trusted Git directory")
    try:
        marker = os.fstat(descriptor)
        return ":".join(
            str(value)
            for value in (
                marker.st_dev,
                marker.st_ino,
                stat.S_IMODE(marker.st_mode),
                marker.st_uid,
                marker.st_nlink,
            )
        )
    finally:
        os.close(descriptor)


def _mutable_directory_marker(marker: os.stat_result) -> str:
    """Return stable identity for a held directory with mutable children."""
    return ":".join(
        str(value)
        for value in (
            marker.st_dev,
            marker.st_ino,
            stat.S_IMODE(marker.st_mode),
            marker.st_uid,
        )
    )


def _mutable_directory_identity(path: Path, label: str) -> str:
    """Bind a mutable directory without treating child-count drift as a swap."""
    descriptor = _open_directory_chain(path, label)
    try:
        return _mutable_directory_marker(os.fstat(descriptor))
    finally:
        os.close(descriptor)


def _bind_repository_git_state(
    repo: Path,
    git: Path,
    environment: dict[str, str],
) -> None:
    repo_fd = _open_directory_chain(repo, "repository")
    try:
        marker = os.stat(".git", dir_fd=repo_fd, follow_symlinks=False)
        if stat.S_ISLNK(marker.st_mode):
            raise VerificationError("repository .git marker must not be a symlink")
        if stat.S_ISDIR(marker.st_mode):
            _safe_directory(marker, repo / ".git")
            marker_kind = "directory"
            marker_digest = ""
            marker_metadata = _mutable_directory_identity(repo / ".git", ".git marker")
            marker_content = None
        elif stat.S_ISREG(marker.st_mode):
            content = _read_regular_at(repo_fd, ".git", repo / ".git", max_bytes=4096)
            marker_kind = "file"
            marker_digest = hashlib.sha256(content).hexdigest()
            marker_metadata = _config_marker(marker)
            marker_content = content
        else:
            raise VerificationError("repository .git marker is not regular")
    finally:
        os.close(repo_fd)
    environment["AGENTIC_VERIFIED_GIT_MARKER_KIND"] = marker_kind
    environment["AGENTIC_VERIFIED_GIT_MARKER_IDENTITY"] = f"{marker.st_dev}:{marker.st_ino}"
    environment["AGENTIC_VERIFIED_GIT_MARKER_METADATA"] = marker_metadata
    environment["AGENTIC_VERIFIED_GIT_MARKER_SHA256"] = marker_digest

    if marker_content is None:
        git_dir = repo / ".git"
    else:
        try:
            marker_text = marker_content.decode("utf-8", "strict")
        except UnicodeError as exc:
            raise VerificationError("repository .git marker is not UTF-8") from exc
        if (
            not marker_text.endswith("\n")
            or marker_text.count("\n") != 1
            or not marker_text.startswith("gitdir: ")
        ):
            raise VerificationError("repository .git marker has an invalid shape")
        raw_git_dir = Path(marker_text.removeprefix("gitdir: ").rstrip("\n"))
        git_dir = raw_git_dir if raw_git_dir.is_absolute() else repo / raw_git_dir
        git_dir = _absolute_normalized(Path(os.path.normpath(os.fspath(git_dir))), "Git directory")
        _open_and_close(git_dir, "Git directory")

    commondir_path = git_dir / "commondir"
    commondir_snapshot = _config_snapshot(git_dir, "commondir", optional=True)
    if commondir_snapshot is None:
        common_dir = git_dir
    else:
        try:
            commondir_text = commondir_snapshot[0].decode("utf-8", "strict")
        except UnicodeError as exc:
            raise VerificationError("Git commondir marker is not UTF-8") from exc
        if (
            not commondir_text.endswith("\n")
            or commondir_text.count("\n") != 1
            or not commondir_text.rstrip("\n")
        ):
            raise VerificationError("Git commondir marker has an invalid shape")
        raw_common = Path(commondir_text.rstrip("\n"))
        common_dir = raw_common if raw_common.is_absolute() else git_dir / raw_common
        common_dir = _absolute_normalized(
            Path(os.path.normpath(os.fspath(common_dir))), "Git common directory"
        )
        _open_and_close(common_dir, "Git common directory")
    _store_config_binding(
        environment,
        "AGENTIC_VERIFIED_COMMONDIR_MARKER",
        commondir_path,
        commondir_snapshot,
    )
    environment["AGENTIC_VERIFIED_GIT_DIR"] = os.fspath(git_dir)
    environment["AGENTIC_VERIFIED_GIT_DIR_IDENTITY"] = _mutable_directory_identity(
        git_dir, "Git directory"
    )
    environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"] = os.fspath(common_dir)
    environment["AGENTIC_VERIFIED_GIT_COMMON_DIR_IDENTITY"] = _mutable_directory_identity(
        common_dir, "Git common directory"
    )


def _author_name(value: str) -> str:
    if (
        not value
        or len(value) > 254
        or value != value.strip()
        or any(ord(character) < 32 for character in value)
        or any(character in value for character in "<>\x7f")
    ):
        raise VerificationError("invalid asserted Git author name")
    return value


def _author_email(value: str) -> str:
    if (
        len(value) > 254
        or re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+", value) is None
        or value.startswith(".")
        or ".." in value
        or value.endswith(".")
    ):
        raise VerificationError("invalid asserted Git author email")
    local, domain = value.rsplit("@", 1)
    if local.endswith(".") or domain.startswith(".") or "." not in domain:
        raise VerificationError("invalid asserted Git author email")
    return value


def verify(
    repo: Path,
    operator_prefix: Path,
    runtime_root: Path,
    git: Path,
    author_name: str,
    author_email: str,
    wheel: Path,
    trust_root: Path,
    release_lock: Path,
    *,
    bootstrap: bool = False,
    install_profile: str = "coordination",
    previous_trust_root: Path | None = None,
    previous_release_lock: Path | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    _require_previous_release_options(bootstrap, previous_trust_root, previous_release_lock)
    _require_platform()
    repo = _absolute_normalized(repo, "repository")
    package_root = _absolute_normalized(Path(__file__).parent, "operator package root")
    files = _package_files(package_root)
    embedded = files.get(EMBEDDED_LOCK)
    if embedded is None:
        raise VerificationError("operator package is missing its embedded lock")
    embedded_value = _load_lock(embedded)
    legacy_bootstrap_lock = files.get(LEGACY_INSTALLER_V4_LOCK)
    if legacy_bootstrap_lock is None:
        raise VerificationError("operator package is missing its legacy installer-v4 lock")
    # Provenance that cannot be embedded in the artifact it identifies (the
    # final wheel digest, embedded-lock digest, and source commit) lives in an
    # operator-held detached receipt.  A repository copy is data, not a trust
    # root, and must match that receipt byte-for-byte on every invocation.
    previous_receipt = None
    if previous_trust_root is not None:
        assert previous_release_lock is not None
        _require_disjoint_trust_root(previous_trust_root, repo, trust_root)
        previous_receipt = _previous_release_receipt(
            previous_trust_root, previous_release_lock
        )
    (
        release_bytes,
        lock,
        repository_snapshot,
        release_snapshot,
        trust_root_identity,
    ) = _detached_release_lock(
        repo,
        trust_root,
        release_lock,
        bootstrap=bootstrap,
        legacy_bootstrap_lock=legacy_bootstrap_lock,
        previous_release_bytes=previous_receipt[0] if previous_receipt is not None else None,
    )
    if _lock_contract(lock) != _lock_contract(embedded_value):
        raise VerificationError("detached release lock differs from the operator wheel contract")
    _require_published_lock(lock)
    wheel = _absolute_normalized(wheel, "release wheel")
    _verify_wheel(wheel, lock)
    trusted_python, runtime_bindings = _verify_runtime(
        lock,
        files,
        package_root,
        operator_prefix,
        runtime_root,
        wheel,
        install_profile,
    )
    runtime_root = _absolute_normalized(runtime_root, "operator runtime root")
    git_profile = _runtime_profile(lock)["tools"]["git"]
    trusted_git = _profile_tool(runtime_root, git_profile, "trusted Git")
    if trusted_git != git:
        raise VerificationError("selected Git path differs from the reviewed runtime profile")
    environment = _trusted_environment(
        repo,
        trusted_git,
        _author_name(author_name),
        _author_email(author_email),
    )
    environment.update(runtime_bindings)
    environment["AGENTIC_VERIFIED_RELEASE_ROOT"] = os.fspath(trust_root)
    environment["AGENTIC_VERIFIED_RELEASE_ROOT_IDENTITY"] = trust_root_identity
    _store_config_binding(
        environment,
        "AGENTIC_VERIFIED_RELEASE_LOCK",
        release_lock,
        release_snapshot,
    )
    environment["AGENTIC_VERIFIED_GIT_EXECUTABLE_IDENTITY"] = _regular_identity(trusted_git)
    environment["AGENTIC_VERIFIED_PYTHON"] = os.fspath(trusted_python)
    environment["AGENTIC_VERIFIED_PYTHON_IDENTITY"] = _regular_identity(trusted_python)
    environment["AGENTIC_VERIFIED_REPO_LOCK_PATH"] = os.fspath(repo / ".agents/toolchain-lock.json")
    migration = repository_snapshot is not None and repository_snapshot[0] != release_bytes
    context_lock = repository_snapshot[0] if migration else release_bytes
    environment["AGENTIC_VERIFIED_REPO_LOCK_SHA256"] = hashlib.sha256(context_lock).hexdigest()
    agents_path = repo / ".agents"
    if agents_path.exists():
        environment["AGENTIC_VERIFIED_REPO_AGENTS_STATE"] = "present"
        environment["AGENTIC_VERIFIED_REPO_AGENTS_IDENTITY"] = _mutable_directory_identity(
            agents_path, "repository lock parent"
        )
    else:
        environment["AGENTIC_VERIFIED_REPO_AGENTS_STATE"] = "absent"
    if repository_snapshot is None:
        environment["AGENTIC_VERIFIED_REPO_LOCK_STATE"] = "bootstrap-absent"
    elif migration:
        environment["AGENTIC_VERIFIED_REPO_LOCK_STATE"] = "migration-existing"
        environment["AGENTIC_VERIFIED_REPO_LOCK_MARKER"] = repository_snapshot[1]
        environment["AGENTIC_VERIFIED_REPO_LOCK_TARGET_SHA256"] = hashlib.sha256(
            release_bytes
        ).hexdigest()
    else:
        environment["AGENTIC_VERIFIED_REPO_LOCK_STATE"] = "present"
        environment["AGENTIC_VERIFIED_REPO_LOCK_MARKER"] = repository_snapshot[1]
    _bind_repository_git_state(repo, trusted_git, environment)
    _require_disjoint_trust_root(
        trust_root,
        repo,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
    )
    _require_disjoint_trust_root(
        runtime_root,
        repo,
        trust_root,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
    )
    _require_disjoint_trust_root(
        operator_prefix,
        repo,
        trust_root,
        runtime_root,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
    )
    if previous_receipt is not None:
        assert previous_trust_root is not None and previous_release_lock is not None
        _require_disjoint_trust_root(
            previous_trust_root,
            repo,
            trust_root,
            runtime_root,
            operator_prefix,
            Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
            Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
        )
        environment["AGENTIC_VERIFIED_PREVIOUS_RELEASE_ROOT"] = os.fspath(previous_trust_root)
        environment["AGENTIC_VERIFIED_PREVIOUS_RELEASE_ROOT_IDENTITY"] = previous_receipt[2]
        _store_config_binding(
            environment,
            "AGENTIC_VERIFIED_PREVIOUS_RELEASE_LOCK",
            previous_release_lock,
            previous_receipt[1],
        )
    _audit_local_git_config(repo, trusted_git, environment)
    top = _run_bounded(
        [os.fspath(trusted_git), "-C", os.fspath(repo), "rev-parse", "--show-toplevel"],
        environment=environment,
        max_bytes=4096,
    )
    try:
        top_path = Path(top.stdout.decode("utf-8", "strict").strip())
    except UnicodeDecodeError as exc:
        raise VerificationError("repository top-level is not UTF-8") from exc
    if top.returncode != 0 or top_path != repo:
        raise VerificationError("repository must be the exact Git top-level")
    for argument, environment_name, label in (
        ("--absolute-git-dir", "AGENTIC_VERIFIED_GIT_DIR", "Git directory"),
        ("--git-common-dir", "AGENTIC_VERIFIED_GIT_COMMON_DIR", "Git common directory"),
    ):
        if _git_path(repo, trusted_git, environment, argument, label) != Path(
            environment[environment_name]
        ):
            raise VerificationError(f"trusted Git resolved a different repository {label}")
    return lock, environment


def _publication_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verified_toolchain.py publish-service-input",
        description=(
            "Publish one immutable operator artifact to the fixed UID/GID 10001 service boundary."
        ),
    )
    parser.add_argument("--trust-root", type=Path, required=True)
    parser.add_argument("--release-lock", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--source-sha256", required=True)
    parser.add_argument("--destination-root", type=Path, required=True)
    parser.add_argument("--destination-name", required=True)
    parser.add_argument("--kind", choices=tuple(sorted(_SERVICE_PUBLICATION_KINDS)), required=True)
    parser.add_argument(
        "--consumer",
        choices=("service", "postgres"),
        default="service",
        help="Publish for the fixed service UID 10001 or pinned PostgreSQL UID 999.",
    )
    return parser


def _publication_target(kind: str, consumer: str) -> tuple[int, int]:
    if consumer == "service":
        return _SERVICE_RUNTIME_UID, _SERVICE_RUNTIME_GID
    if consumer == "postgres" and kind == "secret":
        return _POSTGRES_RUNTIME_UID, _POSTGRES_RUNTIME_GID
    raise VerificationError("only a secret may be published to the PostgreSQL consumer")


def _read_publication_regular_at(
    directory_fd: int,
    name: str,
    display: Path,
    *,
    expected_uid: int,
    expected_gid: int,
    expected_mode: int = 0o600,
) -> bytes:
    if "/" in name or name in {"", ".", ".."}:
        raise VerificationError(f"unsafe publication filename: {display}")
    before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    descriptor = os.open(
        name,
        os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0),
        dir_fd=directory_fd,
    )
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_uid != expected_uid
            or opened.st_gid != expected_gid
            or stat.S_IMODE(opened.st_mode) != expected_mode
            or opened.st_nlink != 1
            or opened.st_size > _MAX_SERVICE_PUBLICATION_BYTES
            or (before.st_dev, before.st_ino, before.st_size)
            != (opened.st_dev, opened.st_ino, opened.st_size)
        ):
            raise VerificationError(f"unsafe publication file: {display}")
        _reject_fd_access_controls(descriptor, display)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_SERVICE_PUBLICATION_BYTES:
                raise VerificationError(f"publication file is too large: {display}")
            chunks.append(chunk)
        after = os.fstat(descriptor)
        if (
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
            opened.st_nlink,
        ) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
            after.st_nlink,
        ):
            raise VerificationError(f"publication file changed while read: {display}")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _publish_service_bytes(
    destination_fd: int,
    destination_root: Path,
    destination_name: str,
    content: bytes,
    *,
    target_uid: int = _SERVICE_RUNTIME_UID,
    target_gid: int = _SERVICE_RUNTIME_GID,
) -> str:
    """Atomically publish from absence, or accept an exact immutable rerun."""

    if re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}", destination_name
    ) is None or destination_name in {".", ".."}:
        raise VerificationError("service publication name is invalid")
    display = destination_root / destination_name
    try:
        existing = _read_publication_regular_at(
            destination_fd,
            destination_name,
            display,
            expected_uid=target_uid,
            expected_gid=target_gid,
        )
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if existing != content:
            raise VerificationError("service publication already exists with different bytes")
        return "byte-identical"

    temporary_name = f".{destination_name}.tmp-{os.getpid()}-{secrets.token_hex(12)}"
    descriptor = -1
    try:
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=destination_fd,
        )
        os.fchown(descriptor, target_uid, target_gid)
        os.fchmod(descriptor, 0o600)
        offset = 0
        while offset < len(content):
            written = os.write(descriptor, content[offset : offset + 65536])
            if written <= 0:
                raise VerificationError("service publication write made no progress")
            offset += written
        os.fsync(descriptor)
        marker = os.fstat(descriptor)
        if (
            marker.st_uid != target_uid
            or marker.st_gid != target_gid
            or stat.S_IMODE(marker.st_mode) != 0o600
            or marker.st_nlink != 1
            or marker.st_size != len(content)
        ):
            raise VerificationError("service publication staging metadata is invalid")
        os.close(descriptor)
        descriptor = -1
        try:
            os.link(
                temporary_name,
                destination_name,
                src_dir_fd=destination_fd,
                dst_dir_fd=destination_fd,
                follow_symlinks=False,
            )
        except FileExistsError as exc:
            raise VerificationError("service publication raced with another publisher") from exc
        os.unlink(temporary_name, dir_fd=destination_fd)
        os.fsync(destination_fd)
        published = _read_publication_regular_at(
            destination_fd,
            destination_name,
            display,
            expected_uid=target_uid,
            expected_gid=target_gid,
        )
        if published != content:
            raise VerificationError("service publication changed after atomic link")
        return "published"
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary_name, dir_fd=destination_fd)
        except FileNotFoundError:
            pass


def _verify_publication_runtime(
    *,
    trust_root: Path,
    release_lock: Path,
    runtime_root: Path,
    selected_python: Path,
) -> dict[str, Any]:
    release_bytes, lock, _snapshot, _identity = _operator_release_receipt(trust_root, release_lock)
    del release_bytes
    _require_published_lock(lock)
    preflight_path = _absolute_normalized(Path(__file__), "service publisher")
    if preflight_path.parent != trust_root:
        raise VerificationError("service publisher must run from the root-owned release root")
    expected_preflight = lock["package"]["preflight"]
    if (
        preflight_path.name != expected_preflight["filename"]
        or _regular_file_sha256(preflight_path, "service publisher") != expected_preflight["sha256"]
    ):
        raise VerificationError("service publisher differs from release provenance")

    selected_python = _absolute_normalized(selected_python, "service publisher Python")
    runtime_root = _absolute_normalized(runtime_root, "service publisher runtime root")
    profile = _runtime_profile(lock)
    expected_python = profile["python"]
    if (
        selected_python != Path(sys.executable)
        or _validate_executable_chain(selected_python, "service publisher Python")
        != selected_python
        or selected_python
        != _runtime_root_path(
            runtime_root,
            expected_python["base_executable_relative_path"],
            "service publisher Python",
        )
        or _regular_file_sha256(selected_python, "service publisher Python", executable=True)
        != expected_python["base_executable_sha256"]
        or platform.python_version() != expected_python["version"]
        or sys.implementation.cache_tag != profile["platform"]["python_cache_tag"]
    ):
        raise VerificationError("service publisher Python differs from release provenance")
    base_prefix = _absolute_normalized(Path(sys.base_prefix), "service publisher base prefix")
    stdlib_root = _absolute_normalized(
        Path(sysconfig.get_path("stdlib")), "service publisher stdlib"
    )
    try:
        stdlib_root.relative_to(base_prefix)
    except ValueError as exc:
        raise VerificationError("service publisher stdlib is outside its base prefix") from exc
    stdlib_files = _runtime_stdlib_files(stdlib_root)
    if (
        len(stdlib_files) != expected_python["stdlib_file_count"]
        or _tree_digest(stdlib_files) != expected_python["stdlib_tree_sha256"]
    ):
        raise VerificationError("service publisher stdlib differs from release provenance")
    _profile_runtime_library(base_prefix, expected_python)
    return lock


def _publish_service_input(arguments: list[str]) -> int:
    args = _publication_parser().parse_args(arguments)
    source_fd = -1
    destination_fd = -1
    try:
        _require_platform()
        if (
            os.geteuid() != 0
            or not sys.flags.isolated
            or not sys.flags.no_site
            or not sys.dont_write_bytecode
            or sys.prefix != sys.base_prefix
        ):
            raise VerificationError(
                "service publication requires root and the reviewed base Python with -I -S -B"
            )
        raw_source_uid = os.environ.get("SUDO_UID", "")
        raw_source_gid = os.environ.get("SUDO_GID", "")
        if (
            not raw_source_uid.isdigit()
            or not raw_source_gid.isdigit()
            or int(raw_source_uid) <= 0
            or int(raw_source_gid) <= 0
        ):
            raise VerificationError("service publication requires an authenticated sudo caller")
        source_uid = int(raw_source_uid)
        source_gid = int(raw_source_gid)
        target_uid, target_gid = _publication_target(args.kind, args.consumer)
        source_root = _absolute_normalized(args.source_root, "publication source root")
        source = _absolute_normalized(args.source, "publication source")
        destination_root = _absolute_normalized(args.destination_root, "service publication root")
        if source.parent != source_root or source.name in {"", ".", ".."}:
            raise VerificationError("publication source must be a direct source-root child")
        if (
            SHA256.fullmatch(args.source_sha256) is None
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}", args.destination_name) is None
        ):
            raise VerificationError("publication digest or destination name is malformed")
        for first, second in (
            (source_root, destination_root),
            (args.trust_root, source_root),
            (args.trust_root, destination_root),
            (args.runtime_root, source_root),
            (args.runtime_root, destination_root),
        ):
            try:
                first.relative_to(second)
                overlap = True
            except ValueError:
                try:
                    second.relative_to(first)
                    overlap = True
                except ValueError:
                    overlap = False
            if overlap:
                raise VerificationError("service publication roots must remain disjoint")

        _verify_publication_runtime(
            trust_root=args.trust_root,
            release_lock=args.release_lock,
            runtime_root=args.runtime_root,
            selected_python=args.python,
        )
        source_fd = _open_publication_directory_chain(
            source_root,
            "publication source root",
            allowed_uids=frozenset({0, source_uid}),
            final_uid=source_uid,
        )
        destination_fd = _open_publication_directory_chain(
            destination_root,
            "service publication root",
            allowed_uids=frozenset({0, target_uid}),
            final_uid=target_uid,
        )
        source_bytes = _read_publication_regular_at(
            source_fd,
            source.name,
            source,
            expected_uid=source_uid,
            expected_gid=source_gid,
        )
        if hashlib.sha256(source_bytes).hexdigest() != args.source_sha256:
            raise VerificationError("publication source differs from the expected digest")
        if args.kind != "secret":
            try:
                document = json.loads(source_bytes)
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise VerificationError("service publication is not valid JSON") from exc
            if not isinstance(document, dict):
                raise VerificationError("service publication JSON must be an object")
        status = _publish_service_bytes(
            destination_fd,
            destination_root,
            args.destination_name,
            source_bytes,
            target_uid=target_uid,
            target_gid=target_gid,
        )
        print(
            json.dumps(
                {
                    "destination": os.fspath(destination_root / args.destination_name),
                    "sha256": args.source_sha256,
                    "status": status,
                    "uid": target_uid,
                    "gid": target_gid,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    except (OSError, UnicodeError, VerificationError) as exc:
        print(f"verified service publication refused: {exc}", file=sys.stderr)
        return 1
    finally:
        if destination_fd >= 0:
            os.close(destination_fd)
        if source_fd >= 0:
            os.close(source_fd)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--operator-prefix", type=Path, required=True)
    parser.add_argument(
        "--install-profile", choices=tuple(sorted(_INSTALL_PROFILE_EXTRAS)), required=True
    )
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--git", type=Path, required=True)
    parser.add_argument("--author-name", required=True)
    parser.add_argument("--author-email", required=True)
    parser.add_argument("--trust-root", type=Path, required=True)
    parser.add_argument("--release-lock", type=Path, required=True)
    parser.add_argument("--previous-trust-root", type=Path)
    parser.add_argument("--previous-release-lock", type=Path)
    parser.add_argument("--governance-url")
    parser.add_argument("--governance-credential-root", type=Path)
    parser.add_argument("--governance-origin-file", type=Path)
    parser.add_argument("--governance-token-file", type=Path)
    parser.add_argument("--active-binding-file", type=Path)
    parser.add_argument("--governance-session-id")
    parser.add_argument("--governance-task-id")
    parser.add_argument("--governance-fencing-token", type=int)
    parser.add_argument("--operator-data-root", type=Path)
    # App-backed claim authority (docs/specs/app-backed-claim-authority.md §5):
    # accepted only together, only for agentic-task claim/complete/list/doctor.
    parser.add_argument("--claim-authority-app-id", type=int)
    parser.add_argument("--claim-authority-installation-id", type=int)
    parser.add_argument("--claim-authority-key-file", type=Path)
    parser.add_argument("--claim-authority-operator-prefix", type=Path)
    parser.add_argument("--claim-authority-repository-id", type=int)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument(
        "tool",
        choices=("verify", *tuple(sorted(_LAUNCHER_MODULES))),
    )
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    return parser


def _generation_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verified_toolchain.py generate-lock",
        description="Generate the deterministic two-stage operator toolchain lock.",
    )
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--uv-lock", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument(
        "--install-profile", choices=tuple(sorted(_INSTALL_PROFILE_EXTRAS)), required=True
    )
    parser.add_argument("--git", type=Path, required=True)
    parser.add_argument("--docker", type=Path, required=True)
    parser.add_argument("--hash-tool", type=Path, required=True)
    parser.add_argument("--provisioner", type=Path, required=True)
    parser.add_argument("--site-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mode", choices=("template", "published"), required=True)
    return parser


def _preflight_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verified_toolchain.py preflight",
        description="Authenticate a release bundle before provisioning its operator venv.",
    )
    parser.add_argument("--trust-root", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument(
        "--install-profile", choices=tuple(sorted(_INSTALL_PROFILE_EXTRAS)), required=True
    )
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--git", type=Path, required=True)
    parser.add_argument("--docker", type=Path, required=True)
    parser.add_argument("--hash-tool", type=Path, required=True)
    parser.add_argument("--provisioner", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--wheel", type=Path, required=True)
    return parser


def _release_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verified_toolchain.py release-bundle",
        description=(
            "Build an exact clean commit twice and atomically publish its detached "
            "operator release bundle."
        ),
    )
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--uv-lock", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument(
        "--install-profile", choices=tuple(sorted(_INSTALL_PROFILE_EXTRAS)), required=True
    )
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--git", type=Path, required=True)
    parser.add_argument("--docker", type=Path, required=True)
    parser.add_argument("--hash-tool", type=Path, required=True)
    parser.add_argument("--provisioner", type=Path, required=True)
    parser.add_argument("--site-root", type=Path, required=True)
    parser.add_argument("--build-cache-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--source-date-epoch", type=int, required=True)
    return parser


def _release_input_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verified_toolchain.py validate-release-inputs",
        description="Validate reviewed release inputs before creating profile environments.",
    )
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--uv-lock", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--stage-root", type=Path, required=True)
    parser.add_argument("--snapshot-root", type=Path, required=True)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--git", type=Path, required=True)
    parser.add_argument("--docker", type=Path, required=True)
    parser.add_argument("--hash-tool", type=Path, required=True)
    parser.add_argument("--provisioner", type=Path, required=True)
    parser.add_argument("--reviewed-input", action="append", default=[])
    return parser


def _profile_publication_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verified_toolchain.py publish-profile-output",
        description="Atomically publish one completed platform profile matrix.",
    )
    parser.add_argument("--staging-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    return parser


def _require_release_template_binding(
    template_path: Path,
    committed_template: Path,
    chained_template: Path,
    template_bytes: bytes,
    committed_bytes: bytes,
) -> None:
    """Accept the committed template or its byte-identical platform handoff."""

    if template_path not in {committed_template, chained_template}:
        raise VerificationError("release template path is outside the reviewed chain")
    if template_bytes != committed_bytes:
        raise VerificationError("release template differs from the exact clean source commit")


def _require_release_template(template: dict[str, Any]) -> None:
    """Require a complete multi-platform template with only detached fields blank."""
    if template != _lock_contract(template):
        raise VerificationError(
            "release template must leave only detached provenance fields unpublished"
        )
    candidate = deepcopy(template)
    candidate["package"]["reviewed_source"]["commit"] = "1" * 40
    candidate["package"]["wheel"]["sha256"] = "1" * 64
    candidate["package"]["wheel"]["embedded_lock_sha256"] = "1" * 64
    for profile in candidate["runtime_profiles"].values():
        profile["distributions"]["multi-agentic"]["artifact"]["sha256"] = "1" * 64
    _require_published_lock(candidate)


def _release_environment(
    *,
    python: Path,
    git: Path,
    provisioner: Path,
    cache_root: Path,
    temporary_root: Path,
    source_date_epoch: int,
) -> dict[str, str]:
    if not 315_532_800 <= source_date_epoch <= 4_102_444_800:
        raise VerificationError("release SOURCE_DATE_EPOCH is outside the supported range")
    return {
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_GRAFT_FILE": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "HOME": os.fspath(cache_root),
        "LC_ALL": "C",
        "PATH": os.pathsep.join(
            dict.fromkeys(
                (
                    os.fspath(python.parent),
                    os.fspath(git.parent),
                    os.fspath(provisioner.parent),
                    "/usr/bin",
                    "/bin",
                )
            )
        ),
        "PYTHONNOUSERSITE": "1",
        "SOURCE_DATE_EPOCH": str(source_date_epoch),
        "TMPDIR": os.fspath(temporary_root),
        "UV_CACHE_DIR": os.fspath(cache_root),
        "UV_LINK_MODE": "copy",
        "UV_NO_PROGRESS": "1",
        "UV_OFFLINE": "1",
        "UV_PYTHON": os.fspath(python),
        "UV_PYTHON_DOWNLOADS": "never",
    }


def _release_build_arguments(
    provisioner: Path,
    build_constraints: Path,
    destination: Path,
    source_root: Path,
) -> list[str]:
    """Return the fail-closed, hash-constrained offline wheel build command."""
    return [
        os.fspath(provisioner),
        "build",
        "--offline",
        "--no-config",
        "--require-hashes",
        "--build-constraints",
        os.fspath(build_constraints),
        "--no-create-gitignore",
        "--wheel",
        "--out-dir",
        os.fspath(destination),
        os.fspath(source_root),
    ]


def _validate_release_inputs(arguments: list[str]) -> int:
    args = _release_input_parser().parse_args(arguments)
    try:
        _require_platform()
        if (
            not sys.flags.isolated
            or not sys.flags.no_site
            or not sys.dont_write_bytecode
            or sys.prefix != sys.base_prefix
        ):
            raise VerificationError(
                "release input validation requires the reviewed base Python with -I -S -B"
            )
        source_root = _absolute_normalized(args.source_root, "reviewed source root")
        runtime_root = _absolute_normalized(args.runtime_root, "release runtime root")
        stage_root = _absolute_normalized(args.stage_root, "release stage root")
        snapshot_root = _absolute_normalized(args.snapshot_root, "release input snapshot")
        template_path = _absolute_normalized(args.template, "embedded release template")
        uv_lock_path = _absolute_normalized(args.uv_lock, "reviewed uv lock")
        expected_template = source_root / "src" / EMBEDDED_LOCK
        expected_platform_template = (
            stage_root / "Darwin-arm64-cpython-314/templates/04-darwin-worker.json"
        )
        expected_uv_lock = source_root / "uv.lock"
        expected_verifier = source_root / "src/agentic_task/verified_toolchain.py"
        if (
            template_path not in {expected_template, expected_platform_template}
            or uv_lock_path != expected_uv_lock
            or _absolute_normalized(Path(__file__), "release verifier") != expected_verifier
            or tuple(args.reviewed_input) != _RELEASE_REQUIREMENT_INPUTS
        ):
            raise VerificationError(
                "release validation requires the exact verifier, locks, and requirement inputs"
            )
        _open_and_close(source_root, "reviewed source root")
        _open_and_close(runtime_root, "release runtime root")
        stage_fd = _open_directory_chain(stage_root, "release stage root")
        try:
            stage_marker = os.fstat(stage_fd)
            if stage_marker.st_uid != os.getuid() or stat.S_IMODE(stage_marker.st_mode) != 0o700:
                raise VerificationError("release stage root must be current-owner mode 0700")
        finally:
            os.close(stage_fd)
        _require_disjoint_trust_root(stage_root, source_root, runtime_root)
        try:
            snapshot_relative = snapshot_root.relative_to(stage_root)
        except ValueError as exc:
            raise VerificationError("release input snapshot must be below the stage root") from exc
        if not snapshot_relative.parts:
            raise VerificationError("release input snapshot must be below the stage root")

        selected_python = _absolute_normalized(args.python, "release base Python")
        selected_git = _verify_git(args.git)
        selected_tools = {
            "docker": _verify_git(args.docker),
            "git": selected_git,
            "hash": _verify_git(args.hash_tool),
            "provisioner": _verify_git(args.provisioner),
        }
        if (
            Path(sys.executable) != selected_python
            or _validate_executable_chain(selected_python, "release base Python") != selected_python
        ):
            raise VerificationError("release input validation uses a different base Python")

        template_bytes = _read_external_lock(template_path)
        template = _load_lock(template_bytes)
        _require_release_template(template)
        profile = _runtime_profile(template)
        expected_platform = profile["platform"]
        expected_runtime_python = profile["python"]
        expected_python = _runtime_root_path(
            runtime_root,
            expected_runtime_python["base_executable_relative_path"],
            "release profile base Python",
        )
        if (
            selected_python != expected_python
            or _regular_file_sha256(selected_python, "release base Python", executable=True)
            != expected_runtime_python["base_executable_sha256"]
            or platform.system() != expected_platform["system"]
            or platform.machine() != expected_platform["machine"]
            or sys.implementation.cache_tag != expected_platform["python_cache_tag"]
            or expected_platform["compatibility_tag"] != _runtime_compatibility_tag()
            or platform.python_implementation().lower()
            != expected_runtime_python["implementation"]
            or platform.python_version() != expected_runtime_python["version"]
        ):
            raise VerificationError("release base Python differs from the reviewed profile")
        base_prefix = _absolute_normalized(Path(sys.base_prefix), "release base Python prefix")
        if selected_python.parent != base_prefix / "bin":
            raise VerificationError("release base Python is outside its canonical prefix")
        stdlib_root = _absolute_normalized(
            Path(sysconfig.get_path("stdlib")), "release base Python stdlib"
        )
        try:
            stdlib_root.relative_to(base_prefix)
        except ValueError as exc:
            raise VerificationError(
                "release base Python stdlib is outside its canonical prefix"
            ) from exc
        stdlib_zip = base_prefix / f"lib/python{sys.version_info.major}{sys.version_info.minor}.zip"
        if _config_snapshot(stdlib_zip.parent, stdlib_zip.name, optional=True) is not None:
            raise VerificationError("release base Python stdlib zip must remain absent")
        stdlib_files = _runtime_stdlib_files(stdlib_root)
        if (
            len(stdlib_files) != expected_runtime_python["stdlib_file_count"]
            or _tree_digest(stdlib_files) != expected_runtime_python["stdlib_tree_sha256"]
        ):
            raise VerificationError("release base Python stdlib differs from the reviewed profile")
        _profile_runtime_library(base_prefix, expected_runtime_python)
        for name, selected in selected_tools.items():
            if _profile_tool(runtime_root, profile["tools"][name], f"release {name}") != selected:
                raise VerificationError(f"release {name} differs from the reviewed profile")

        source_commit, source_files, committed_uv_lock = _reviewed_source_package(
            source_root, selected_git
        )
        _require_release_template_binding(
            template_path,
            expected_template,
            expected_platform_template,
            template_bytes,
            source_files[EMBEDDED_LOCK],
        )
        if (
            _read_external_file(uv_lock_path, "reviewed uv lock", 16 * 1024 * 1024)
            != committed_uv_lock
            or _read_external_file(expected_verifier, "release verifier", _MAX_RUNTIME_FILE_BYTES)
            != source_files["agentic_task/verified_toolchain.py"]
            or hashlib.sha256(source_files["agentic_task/verified_toolchain.py"]).hexdigest()
            != template["package"]["preflight"]["sha256"]
        ):
            raise VerificationError("release inputs differ from the exact clean source commit")
        reviewed_inputs: dict[str, bytes] = {}
        for relative_path in args.reviewed_input:
            reviewed_inputs[PurePosixPath(relative_path).name] = _reviewed_source_file(
                source_root,
                selected_git,
                source_commit,
                relative_path,
                label=f"reviewed release input {relative_path}",
                max_bytes=_MAX_CONFIG_BYTES,
            )
        wheel_path = _absolute_normalized(args.wheel, "release wheel")
        wheel_bytes = _read_external_file(wheel_path, "release wheel", _MAX_WHEEL_BYTES)
        snapshot_inputs = {
            **reviewed_inputs,
            "template.json": template_bytes,
            "uv.lock": committed_uv_lock,
            "verified_toolchain.py": source_files["agentic_task/verified_toolchain.py"],
            wheel_path.name: wheel_bytes,
        }
        _write_private_release_snapshot(snapshot_root, snapshot_inputs)
        snapshot_wheel = snapshot_root / wheel_path.name
        wheel_files, _metadata_digests = _wheel_release_inventory(snapshot_wheel)
        wheel_payload = {
            name: content for name, content in wheel_files.items() if name != EMBEDDED_LOCK
        }
        source_payload = {
            name: content for name, content in source_files.items() if name != EMBEDDED_LOCK
        }
        if wheel_payload != source_payload:
            raise VerificationError(
                "release wheel payload differs from the exact reviewed source commit"
            )
        print(
            json.dumps({"commit": source_commit, "profile": _runtime_profile_key()}, sort_keys=True)
        )
    except (OSError, UnicodeError, VerificationError, zipfile.BadZipFile) as exc:
        print(f"release input validation refused: {exc}", file=sys.stderr)
        return 1
    return 0


def _publish_profile_output(arguments: list[str]) -> int:
    args = _profile_publication_parser().parse_args(arguments)
    try:
        _require_platform()
        if not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode:
            raise VerificationError(
                "profile publication requires the reviewed base Python with -I -S -B"
            )
        _retarget_profile_output(args.staging_root, args.output_root)
        _publish_directory_noreplace(args.staging_root, args.output_root)
    except (OSError, UnicodeError, VerificationError) as exc:
        print(f"profile publication refused: {exc}", file=sys.stderr)
        return 1
    print(os.fspath(args.output_root))
    return 0


def _require_release_bundle_inventory(staging_root: Path, wheel_name: str) -> None:
    expected = ("toolchain-lock.json", "verified_toolchain.py", wheel_name)
    if sorted(os.listdir(staging_root)) != sorted(expected):
        raise VerificationError("release bundle contains an unexpected artifact")


def _release_bundle(arguments: list[str]) -> int:
    args = _release_parser().parse_args(arguments)
    staging_root: Path | None = None
    parent_fd = -1
    stage_fd = -1
    try:
        _require_platform()
        if (
            not sys.flags.isolated
            or not sys.flags.no_site
            or not sys.dont_write_bytecode
            or sys.prefix != sys.base_prefix
        ):
            raise VerificationError(
                "release engineering requires the reviewed base Python with -I -S -B"
            )

        source_root = _absolute_normalized(args.source_root, "reviewed source root")
        template_path = _absolute_normalized(args.template, "embedded release template")
        uv_lock_path = _absolute_normalized(args.uv_lock, "reviewed uv lock")
        expected_template = source_root / "src/agentic_task/resources/toolchain-lock.json"
        expected_uv_lock = source_root / "uv.lock"
        expected_verifier = source_root / "src/agentic_task/verified_toolchain.py"
        if (
            template_path != expected_template
            or uv_lock_path != expected_uv_lock
            or _absolute_normalized(Path(__file__), "release verifier") != expected_verifier
        ):
            raise VerificationError(
                "release engineering must run the exact verifier and locks from the reviewed source"
            )

        runtime_root = _absolute_normalized(args.runtime_root, "release runtime root")
        selected_python = _absolute_normalized(args.python, "release base Python")
        selected_git = _verify_git(args.git)
        selected_docker = _verify_git(args.docker)
        selected_hash = _verify_git(args.hash_tool)
        selected_provisioner = _verify_git(args.provisioner)
        if (
            Path(sys.executable) != selected_python
            or _validate_executable_chain(selected_python, "release base Python") != selected_python
        ):
            raise VerificationError("release command is not running under the selected base Python")

        template_bytes = _read_external_lock(template_path)
        template = _load_lock(template_bytes)
        _require_release_template(template)
        profile = _runtime_profile(template)
        expected_python = _runtime_root_path(
            runtime_root,
            profile["python"]["base_executable_relative_path"],
            "release profile base Python",
        )
        if selected_python != expected_python:
            raise VerificationError("release base Python differs from the reviewed profile")
        if (
            _regular_file_sha256(selected_python, "release base Python", executable=True)
            != profile["python"]["base_executable_sha256"]
            or platform.system() != profile["platform"]["system"]
            or platform.machine() != profile["platform"]["machine"]
            or sys.implementation.cache_tag != profile["platform"]["python_cache_tag"]
        ):
            raise VerificationError(
                "release base Python identity differs from the reviewed profile"
            )
        for name, selected in (
            ("docker", selected_docker),
            ("git", selected_git),
            ("hash", selected_hash),
            ("provisioner", selected_provisioner),
        ):
            if _profile_tool(runtime_root, profile["tools"][name], f"release {name}") != selected:
                raise VerificationError(f"release {name} differs from the reviewed profile")

        site_root = _absolute_normalized(args.site_root, "release site-packages")
        if len(site_root.parents) < 3:
            raise VerificationError("release site-packages layout is invalid")
        operator_prefix = site_root.parents[2]
        _open_and_close(site_root, "release site-packages")
        cache_root = _absolute_normalized(args.build_cache_root, "release build cache")
        cache_fd = _open_directory_chain(cache_root, "release build cache")
        try:
            cache_marker = os.fstat(cache_fd)
            if cache_marker.st_uid != os.getuid() or stat.S_IMODE(cache_marker.st_mode) != 0o700:
                raise VerificationError("release build cache must be current-owner mode 0700")
        finally:
            os.close(cache_fd)
        _require_disjoint_trust_root(cache_root, source_root, runtime_root, operator_prefix)
        _require_disjoint_trust_root(operator_prefix, source_root, runtime_root, cache_root)

        source_commit, source_files, committed_uv_lock = _reviewed_source_package(
            source_root, selected_git
        )
        reviewed_source_tree = _reviewed_source_tree(source_root, selected_git, source_commit)
        committed_build_constraints = _reviewed_source_file(
            source_root,
            selected_git,
            source_commit,
            BUILD_CONSTRAINTS,
            label="release build constraints",
            max_bytes=_MAX_CONFIG_BYTES,
        )
        if (
            template_bytes != source_files[EMBEDDED_LOCK]
            or _read_external_file(uv_lock_path, "reviewed uv lock", 16 * 1024 * 1024)
            != committed_uv_lock
            or _read_external_file(expected_verifier, "release verifier", _MAX_RUNTIME_FILE_BYTES)
            != source_files["agentic_task/verified_toolchain.py"]
            or hashlib.sha256(source_files["agentic_task/verified_toolchain.py"]).hexdigest()
            != template["package"]["preflight"]["sha256"]
        ):
            raise VerificationError("release inputs differ from the exact clean source commit")

        output_root = _absolute_normalized(args.output_root, "release output root")
        parent_fd = _open_directory_chain(output_root.parent, "release output parent")
        try:
            os.stat(output_root.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise VerificationError("release output root must not already exist")
        staging_name = f".{output_root.name}.staging-{os.getpid()}-{source_commit[:12]}"
        os.mkdir(staging_name, 0o700, dir_fd=parent_fd)
        staging_root = output_root.parent / staging_name
        stage_fd = os.open(
            staging_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        _reject_fd_access_controls(stage_fd, staging_root)
        stage_identity = _mutable_directory_marker(os.fstat(stage_fd))
        _require_disjoint_trust_root(
            staging_root, source_root, runtime_root, operator_prefix, cache_root
        )
        for name in ("build-a", "build-b", "tmp"):
            os.mkdir(name, 0o700, dir_fd=stage_fd)
        build_a = staging_root / "build-a"
        build_b = staging_root / "build-b"
        temporary_root = staging_root / "tmp"
        build_source_a = staging_root / "source-a"
        build_source_b = staging_root / "source-b"
        _materialize_private_source_tree(build_source_a, reviewed_source_tree)
        _materialize_private_source_tree(build_source_b, reviewed_source_tree)
        environment = _release_environment(
            python=selected_python,
            git=selected_git,
            provisioner=selected_provisioner,
            cache_root=cache_root,
            temporary_root=temporary_root,
            source_date_epoch=args.source_date_epoch,
        )
        for destination, build_source in (
            (build_a, build_source_a),
            (build_b, build_source_b),
        ):
            result = _run_bounded(
                _release_build_arguments(
                    selected_provisioner,
                    build_source / BUILD_CONSTRAINTS,
                    destination,
                    build_source,
                ),
                environment=environment,
                max_bytes=_MAX_COMMAND_OUTPUT_BYTES,
                timeout=300,
                cwd=build_source,
            )
            if result.returncode != 0:
                raise VerificationError("deterministic release wheel build failed")

        wheel_name = template["package"]["wheel"]["filename"]
        if sorted(os.listdir(build_a)) != [wheel_name] or sorted(os.listdir(build_b)) != [
            wheel_name
        ]:
            raise VerificationError("release build produced an unexpected artifact inventory")
        wheel_a = build_a / wheel_name
        wheel_b = build_b / wheel_name
        wheel_a_bytes = _read_external_file(wheel_a, "first release wheel", _MAX_WHEEL_BYTES)
        wheel_b_bytes = _read_external_file(wheel_b, "second release wheel", _MAX_WHEEL_BYTES)
        if wheel_a_bytes != wheel_b_bytes:
            raise VerificationError("two clean release wheel builds are not byte-identical")

        after_commit, after_files, after_uv_lock = _reviewed_source_package(
            source_root, selected_git
        )
        after_build_constraints = _reviewed_source_file(
            source_root,
            selected_git,
            after_commit,
            BUILD_CONSTRAINTS,
            label="release build constraints",
            max_bytes=_MAX_CONFIG_BYTES,
        )
        if (
            after_commit != source_commit
            or after_files != source_files
            or after_uv_lock != committed_uv_lock
            or after_build_constraints != committed_build_constraints
        ):
            raise VerificationError("reviewed source changed during the release build")
        wheel_files, _metadata = _wheel_release_inventory(wheel_a)
        if {name: content for name, content in wheel_files.items() if name != EMBEDDED_LOCK} != {
            name: content for name, content in source_files.items() if name != EMBEDDED_LOCK
        }:
            raise VerificationError("release wheel differs from the exact reviewed source tree")

        receipt_path = staging_root / "toolchain-lock.json"
        generation_arguments = [
            "--template",
            os.fspath(template_path),
            "--wheel",
            os.fspath(wheel_a),
            "--uv-lock",
            os.fspath(uv_lock_path),
            "--source-root",
            os.fspath(source_root),
            "--runtime-root",
            os.fspath(runtime_root),
            "--install-profile",
            args.install_profile,
            "--git",
            os.fspath(selected_git),
            "--docker",
            os.fspath(selected_docker),
            "--hash-tool",
            os.fspath(selected_hash),
            "--provisioner",
            os.fspath(selected_provisioner),
            "--site-root",
            os.fspath(site_root),
            "--output",
            os.fspath(receipt_path),
            "--mode",
            "published",
        ]
        if _generate_lock(generation_arguments) != 0:
            raise VerificationError("detached release receipt generation failed")
        receipt = _load_lock(_read_external_lock(receipt_path))
        _require_published_lock(receipt)
        if receipt["package"]["reviewed_source"]["commit"] != source_commit:
            raise VerificationError("detached release receipt changed source commit")
        wheel_path = staging_root / wheel_name
        preflight_path = staging_root / "verified_toolchain.py"
        _write_generated_lock(wheel_path, wheel_a_bytes)
        _write_generated_lock(preflight_path, wheel_files["agentic_task/verified_toolchain.py"])
        for temporary in (build_a, build_b, build_source_a, build_source_b):
            shutil.rmtree(temporary)

        preflight = _run_bounded(
            [
                os.fspath(selected_python),
                "-I",
                "-S",
                "-B",
                "-X",
                f"pycache_prefix={_DISABLED_PYCACHE_PREFIX}",
                os.fspath(preflight_path),
                "preflight",
                "--trust-root",
                os.fspath(staging_root),
                "--runtime-root",
                os.fspath(runtime_root),
                "--install-profile",
                args.install_profile,
                "--lock",
                os.fspath(receipt_path),
                "--python",
                os.fspath(selected_python),
                "--git",
                os.fspath(selected_git),
                "--docker",
                os.fspath(selected_docker),
                "--hash-tool",
                os.fspath(selected_hash),
                "--provisioner",
                os.fspath(selected_provisioner),
                "--source",
                os.fspath(source_root),
                "--wheel",
                os.fspath(wheel_path),
            ],
            environment=environment,
            max_bytes=_MAX_COMMAND_OUTPUT_BYTES,
            timeout=120,
        )
        if preflight.returncode != 0:
            raise VerificationError("published release bundle failed its standalone preflight")
        shutil.rmtree(temporary_root)
        _require_release_bundle_inventory(staging_root, wheel_name)

        current = os.stat(staging_name, dir_fd=parent_fd, follow_symlinks=False)
        if _mutable_directory_marker(current) != stage_identity:
            raise VerificationError("release staging root changed before publication")
        try:
            os.stat(output_root.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise VerificationError("release output appeared during publication")
        os.rename(staging_name, output_root.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
        staging_root = None
        print(
            json.dumps(
                {
                    "commit": source_commit,
                    "output_root": os.fspath(output_root),
                    "install_profile": args.install_profile,
                    "profile": _runtime_profile_key(),
                    "wheel": wheel_name,
                    "wheel_sha256": hashlib.sha256(wheel_a_bytes).hexdigest(),
                },
                sort_keys=True,
            )
        )
    except (OSError, UnicodeError, VerificationError, zipfile.BadZipFile) as exc:
        print(f"verified release bundle generation refused: {exc}", file=sys.stderr)
        return 1
    finally:
        if stage_fd >= 0:
            os.close(stage_fd)
        if parent_fd >= 0:
            os.close(parent_fd)
        if staging_root is not None:
            shutil.rmtree(staging_root, ignore_errors=True)
    return 0


def _preflight(arguments: list[str]) -> int:
    args = _preflight_parser().parse_args(arguments)
    try:
        _require_platform()
        if (
            not sys.flags.isolated
            or not sys.flags.no_site
            or not sys.dont_write_bytecode
            or sys.prefix != sys.base_prefix
        ):
            raise VerificationError(
                "release preflight requires the reviewed base Python with -I -S -B"
            )
        trust_root = _absolute_normalized(args.trust_root, "operator trust root")
        release_bytes, lock, _snapshot, _identity = _operator_release_receipt(trust_root, args.lock)
        del release_bytes
        _require_published_lock(lock)

        preflight_path = _absolute_normalized(Path(__file__), "standalone preflight")
        if preflight_path.parent != trust_root:
            raise VerificationError(
                "standalone preflight must be a direct child of the operator trust root"
            )
        expected_preflight = lock["package"]["preflight"]
        if (
            preflight_path.name != expected_preflight["filename"]
            or _regular_file_sha256(preflight_path, "standalone preflight")
            != expected_preflight["sha256"]
        ):
            raise VerificationError("standalone preflight differs from release provenance")

        selected_python = _absolute_normalized(args.python, "reviewed base Python")
        runtime_root = _absolute_normalized(args.runtime_root, "operator runtime root")
        _open_and_close(runtime_root, "operator runtime root")
        if (
            selected_python != Path(sys.executable)
            or _validate_executable_chain(selected_python, "reviewed base Python")
            != selected_python
        ):
            raise VerificationError("preflight is not running under the selected base Python")
        runtime_profile = _runtime_profile(lock)
        _install_profile(lock, args.install_profile)
        expected_platform = runtime_profile["platform"]
        expected_python = runtime_profile["python"]
        if selected_python != _runtime_root_path(
            runtime_root,
            expected_python["base_executable_relative_path"],
            "profile base Python",
        ):
            raise VerificationError("selected base Python is outside the reviewed runtime root")
        if (
            platform.system() != expected_platform["system"]
            or platform.machine() != expected_platform["machine"]
            or sys.implementation.cache_tag != expected_platform["python_cache_tag"]
            or platform.python_implementation().lower() != expected_python["implementation"]
            or platform.python_version() != expected_python["version"]
        ):
            raise VerificationError("base Python does not match a published runtime profile")
        python_digest = _regular_file_sha256(
            selected_python, "reviewed base Python", executable=True
        )
        if python_digest != expected_python["base_executable_sha256"]:
            raise VerificationError("base Python differs from release provenance")

        base_prefix = _absolute_normalized(Path(sys.base_prefix), "reviewed base Python prefix")
        if selected_python.parent != base_prefix / "bin":
            raise VerificationError("reviewed base Python is outside its canonical prefix")
        stdlib_root = _absolute_normalized(
            Path(sysconfig.get_path("stdlib")), "reviewed base Python stdlib"
        )
        try:
            stdlib_root.relative_to(base_prefix)
        except ValueError as exc:
            raise VerificationError("reviewed stdlib is outside the base Python prefix") from exc
        stdlib_zip = base_prefix / f"lib/python{sys.version_info.major}{sys.version_info.minor}.zip"
        if _config_snapshot(stdlib_zip.parent, stdlib_zip.name, optional=True) is not None:
            raise VerificationError("base Python stdlib zip must remain absent")
        stdlib_files = _runtime_stdlib_files(stdlib_root)
        if (
            len(stdlib_files) != expected_python["stdlib_file_count"]
            or _tree_digest(stdlib_files) != expected_python["stdlib_tree_sha256"]
        ):
            raise VerificationError("base Python stdlib differs from release provenance")
        _profile_runtime_library(base_prefix, expected_python)

        selected_tools = {
            "docker": args.docker,
            "git": args.git,
            "hash": args.hash_tool,
            "provisioner": args.provisioner,
        }
        reviewed_tools: dict[str, Path] = {}
        for name, selected in selected_tools.items():
            executable = _profile_tool(
                runtime_root, runtime_profile["tools"][name], f"reviewed {name}"
            )
            if executable != selected:
                raise VerificationError(f"selected {name} path differs from release provenance")
            reviewed_tools[name] = executable

        source_root = _absolute_normalized(args.source, "reviewed source root")
        _require_disjoint_trust_root(trust_root, source_root)
        _require_disjoint_trust_root(runtime_root, trust_root, source_root)
        commit, source_files, uv_lock = _reviewed_source_package(source_root, reviewed_tools["git"])
        reviewed_source = lock["package"]["reviewed_source"]
        if (
            commit != reviewed_source["commit"]
            or hashlib.sha256(uv_lock).hexdigest() != reviewed_source["uv_lock_sha256"]
            or len(source_files) - 1 != lock["package_file_count"]
            or _tree_digest(source_files) != lock["package_tree_sha256"]
        ):
            raise VerificationError("reviewed source differs from release provenance")

        wheel_files, wheel_metadata_digests = _wheel_release_inventory(args.wheel)
        embedded = _load_lock(wheel_files[EMBEDDED_LOCK])
        if _lock_contract(lock) != _lock_contract(embedded):
            raise VerificationError("release wheel embeds a different toolchain contract")
        if wheel_metadata_digests != lock["package"]["wheel"]["metadata_sha256"]:
            raise VerificationError("release wheel installer metadata differs from provenance")
        source_payload = {
            name: content for name, content in source_files.items() if name != EMBEDDED_LOCK
        }
        wheel_payload = {
            name: content for name, content in wheel_files.items() if name != EMBEDDED_LOCK
        }
        if source_payload != wheel_payload:
            raise VerificationError("release wheel differs from the reviewed source commit")
        if (
            hashlib.sha256(wheel_files["agentic_task/verified_toolchain.py"]).hexdigest()
            != (expected_preflight["sha256"])
        ):
            raise VerificationError("release wheel contains a different preflight implementation")
        _verify_wheel(args.wheel, lock)
    except (OSError, UnicodeError, VerificationError, zipfile.BadZipFile) as exc:
        print(f"verified release preflight refused: {exc}", file=sys.stderr)
        return 1
    print(
        "verified release bundle: "
        f"{_runtime_profile_key()}/{args.install_profile} "
        f"at {lock['package']['reviewed_source']['commit']}"
    )
    return 0


def _generate_lock(arguments: list[str]) -> int:
    args = _generation_parser().parse_args(arguments)
    try:
        _require_platform()
        template_bytes = _read_external_lock(args.template)
        template = _load_lock(template_bytes)
        wheel_files, wheel_metadata_digests = _wheel_release_inventory(args.wheel)
        embedded = _load_lock(wheel_files[EMBEDDED_LOCK])
        uv_lock = _read_external_file(args.uv_lock, "uv lock", 16 * 1024 * 1024)
        source_commit, source_files, committed_uv_lock = _reviewed_source_package(
            args.source_root, args.git
        )
        wheel_payload = {
            name: content for name, content in wheel_files.items() if name != EMBEDDED_LOCK
        }
        source_payload = {
            name: content for name, content in source_files.items() if name != EMBEDDED_LOCK
        }
        if wheel_payload != source_payload:
            raise VerificationError(
                "release wheel payload differs from the exact reviewed source commit"
            )
        if uv_lock != committed_uv_lock:
            raise VerificationError("uv.lock differs from the exact reviewed source commit")
        generated = deepcopy(template)
        generated["package"]["reviewed_source"]["commit"] = (
            "0" * 40 if args.mode == "template" else source_commit
        )
        generated["package"]["reviewed_source"]["uv_lock_sha256"] = hashlib.sha256(
            uv_lock
        ).hexdigest()
        preflight_path = "agentic_task/verified_toolchain.py"
        if preflight_path not in wheel_files:
            raise VerificationError("release wheel is missing the standalone preflight")
        generated["package"]["preflight"] = {
            "filename": "verified_toolchain.py",
            "sha256": hashlib.sha256(wheel_files[preflight_path]).hexdigest(),
        }
        generated["package"]["wheel"]["metadata_sha256"] = wheel_metadata_digests
        generated["package_file_count"] = len(wheel_files) - 1
        generated["package_tree_sha256"] = _tree_digest(wheel_files)
        profile_key = _runtime_profile_key()
        if profile_key not in generated["runtime_profiles"]:
            raise VerificationError(
                f"template has no reviewed dependency set for runtime profile: {profile_key}"
            )
        runtime_profile = generated["runtime_profiles"][profile_key]
        runtime_profile["platform"] = {
            "compatibility_tag": _runtime_compatibility_tag(),
            "machine": platform.machine(),
            "python_cache_tag": sys.implementation.cache_tag,
            "system": platform.system(),
        }
        configured_base_executable = _absolute_normalized(
            Path(getattr(sys, "_base_executable", "")), "generation base Python"
        )
        base_executable = _validate_executable_chain(
            configured_base_executable, "generation base Python"
        )
        # The generator may itself be invoked through a package-manager
        # compatibility symlink.  The profile always records the canonical
        # target that a copied production venv must use.
        stdlib_root = _absolute_normalized(
            Path(sysconfig.get_path("stdlib")).resolve(strict=True),
            "generation base Python stdlib",
        )
        resolved_base_prefix = _absolute_normalized(
            Path(sys.base_prefix).resolve(strict=True), "generation base Python prefix"
        )
        runtime_root = _absolute_normalized(args.runtime_root, "generation runtime root")
        _open_and_close(runtime_root, "generation runtime root")
        if base_executable.parent != resolved_base_prefix / "bin":
            raise VerificationError("generation base Python is outside its canonical prefix")
        try:
            stdlib_root.relative_to(resolved_base_prefix)
        except ValueError as exc:
            raise VerificationError(
                "generation stdlib is outside its canonical base Python prefix"
            ) from exc
        stdlib_files = _runtime_stdlib_files(stdlib_root)
        runtime_library_relative, runtime_library_digest = _generation_runtime_library(
            resolved_base_prefix
        )
        base_executable_digest = _regular_file_sha256(
            base_executable, "generation base Python", executable=True
        )
        site_root = _absolute_normalized(args.site_root, "generation site-packages")
        expected_site_root = (
            site_root.parents[2]
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        if expected_site_root != site_root:
            raise VerificationError("generation site-packages has a noncanonical venv layout")
        generation_prefix = site_root.parents[2]
        runtime_profile["python"] = {
            "base_executable_relative_path": _runtime_root_relative(
                runtime_root, base_executable, "generation base Python"
            ),
            "base_executable_sha256": base_executable_digest,
            "implementation": platform.python_implementation().lower(),
            "runtime_library_relative_path": runtime_library_relative,
            "runtime_library_sha256": runtime_library_digest,
            "stdlib_file_count": len(stdlib_files),
            "stdlib_tree_sha256": _tree_digest(stdlib_files),
            "venv_python_names": _generation_venv_python_names(
                generation_prefix, base_executable_digest
            ),
            "version": platform.python_version(),
        }
        reviewed_tools: dict[str, dict[str, str]] = {}
        for name, path in (
            ("docker", args.docker),
            ("git", args.git),
            ("hash", args.hash_tool),
            ("provisioner", args.provisioner),
        ):
            executable = _verify_git(path)
            reviewed_tools[name] = {
                "relative_path": _runtime_root_relative(
                    runtime_root, executable, f"generation {name} tool"
                ),
                "sha256": _regular_file_sha256(
                    executable, f"generation {name} tool", executable=True
                ),
            }
        runtime_profile["tools"] = reviewed_tools
        site_files = _site_files(site_root)
        installed_tags = _installed_wheel_tags(site_root)
        uv_artifacts = _uv_wheel_artifacts(uv_lock)
        profile_distributions = _generation_install_profile(
            runtime_profile,
            args.install_profile,
            site_root,
            uv_artifacts,
            installed_tags,
        )
        digests = _verify_distributions(
            generated,
            site_root,
            site_files,
            install_profile=args.install_profile,
            verify_tree_digests=False,
            verify_wheel_provenance=False,
        )
        _verify_operator_bin(
            generation_prefix,
            site_root,
            runtime_profile["python"],
            base_executable_digest,
        )
        _smoke_install_profile(generated, args.install_profile, site_root)
        for name, specification in profile_distributions.items():
            canonical = _canonical_distribution_name(name)
            if canonical in digests:
                specification["tree_sha256"] = digests[canonical]
            if canonical == "multi-agentic":
                specification["artifact"] = {
                    "filename": generated["package"]["wheel"]["filename"],
                    "sha256": "0" * 64,
                }
                continue
            artifact = specification["artifact"]
            locked = uv_artifacts.get((canonical, specification["version"]), {})
            if artifact["filename"] not in locked:
                raise VerificationError(
                    f"dependency wheel is absent from the exact uv.lock: {canonical}"
                )
            if not _wheel_filename_tags(artifact["filename"]).intersection(
                installed_tags[canonical]
            ):
                raise VerificationError(
                    f"dependency wheel tags differ from the installed runtime: {canonical}"
                )
            artifact["sha256"] = locked[artifact["filename"]]
        wheel_content = _read_external_file(args.wheel, "release wheel", _MAX_WHEEL_BYTES)
        generated["package"]["wheel"]["sha256"] = (
            "0" * 64 if args.mode == "template" else hashlib.sha256(wheel_content).hexdigest()
        )
        generated["package"]["wheel"]["embedded_lock_sha256"] = (
            "0" * 64
            if args.mode == "template"
            else hashlib.sha256(wheel_files[EMBEDDED_LOCK]).hexdigest()
        )
        for profile in generated["runtime_profiles"].values():
            profile["distributions"]["multi-agentic"]["artifact"]["sha256"] = (
                "0" * 64 if args.mode == "template" else generated["package"]["wheel"]["sha256"]
            )
        canonical = _canonical_lock_bytes(_load_lock(_canonical_lock_bytes(generated)))
        if args.mode == "published" and _lock_contract(generated) != _lock_contract(embedded):
            raise VerificationError(
                "final wheel embeds a stale template; regenerate template and rebuild first"
            )
        _write_generated_lock(args.output, canonical)
    except (OSError, UnicodeError, VerificationError, zipfile.BadZipFile) as exc:
        print(f"verified toolchain lock generation refused: {exc}", file=sys.stderr)
        return 1
    return 0


def _is_bootstrap_request(tool: str, arguments: list[str], repo: Path) -> bool:
    """Recognize the one lock-free operation: exact installed init --apply."""
    if tool != "agentic-task" or len(arguments) < 3 or arguments[:2] != ["init", os.fspath(repo)]:
        return False
    tail = arguments[2:]
    apply_count = 0
    index = 0
    while index < len(tail):
        value = tail[index]
        if value == "--apply":
            apply_count += 1
        elif value == "--json":
            pass
        elif value == "--profile":
            index += 1
            if index >= len(tail) or tail[index] not in {"coordination", "review"}:
                return False
        elif value.startswith("--profile="):
            if value.removeprefix("--profile=") not in {"coordination", "review"}:
                return False
        else:
            return False
        index += 1
    return apply_count == 1


def _policy_verifier_arguments(arguments: list[str], trust_root: Path) -> dict[str, str]:
    valued = {
        "--github-app-id",
        "--github-app-private-key-file",
        "--github-installation-id",
        "--integration-app-id",
        "--key-file",
        "--output",
        "--output-root",
        "--repository",
        "--trust-root",
        "--ttl-seconds",
    }
    required = valued - {"--ttl-seconds"}
    observed: dict[str, str] = {}
    replace_seen = False
    index = 0
    while index < len(arguments):
        raw = arguments[index]
        if raw == "--replace":
            if replace_seen:
                raise VerificationError("policy verifier repeats --replace")
            replace_seen = True
            index += 1
            continue
        if raw.startswith("--") and "=" in raw:
            option, value = raw.split("=", 1)
            index += 1
        else:
            option = raw
            if option not in valued or index + 1 >= len(arguments):
                raise VerificationError("policy verifier has an unsupported argument")
            value = arguments[index + 1]
            index += 2
        if option not in valued or not value or option in observed:
            raise VerificationError("policy verifier has an unsupported or repeated option")
        observed[option] = value
    if not required.issubset(observed):
        raise VerificationError("policy verifier is missing a required option")
    if observed["--trust-root"] != os.fspath(trust_root):
        raise VerificationError("policy verifier trust root differs from the launcher")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", observed["--repository"]) is None:
        raise VerificationError("policy verifier repository identity is invalid")
    for option in ("--github-app-id", "--github-installation-id", "--integration-app-id"):
        if not observed[option].isdigit() or int(observed[option]) < 1:
            raise VerificationError("policy verifier GitHub identifier is invalid")
    ttl = observed.get("--ttl-seconds", "300")
    if not ttl.isdigit() or not 1 <= int(ttl) <= 300:
        raise VerificationError("policy verifier TTL is outside 1..300")
    return observed


def _active_binding_arguments(arguments: list[str]) -> tuple[dict[str, str], tuple[str, ...]]:
    valued = {"--allowed-read-tool", "--output", "--request-id", "--target-branch"}
    required = {"--output", "--request-id", "--target-branch"}
    observed: dict[str, str] = {}
    read_tools: list[str] = []
    index = 0
    while index < len(arguments):
        raw = arguments[index]
        if raw.startswith("--") and "=" in raw:
            option, value = raw.split("=", 1)
            index += 1
        else:
            option = raw
            if option not in valued or index + 1 >= len(arguments):
                raise VerificationError("active binding has an unsupported argument")
            value = arguments[index + 1]
            index += 2
        if option not in valued or not value:
            raise VerificationError("active binding has an unsupported argument")
        if option == "--allowed-read-tool":
            read_tools.append(value)
        elif option in observed:
            raise VerificationError("active binding repeats a single-value option")
        else:
            observed[option] = value
    if not required.issubset(observed):
        raise VerificationError("active binding is missing a required option")
    target = observed["--target-branch"]
    if (
        len(target) > 254
        or target != target.strip()
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", target) is None
        or target.endswith(("/", "."))
        or any(fragment in target for fragment in ("..", "//", "@{"))
    ):
        raise VerificationError("active binding target branch is invalid")
    request_id = observed["--request-id"]
    if (
        len(request_id) > 256
        or request_id != request_id.strip()
        or any(ord(character) < 32 or ord(character) == 127 for character in request_id)
    ):
        raise VerificationError("active binding request ID is invalid")
    if (
        not 1 <= len(read_tools) <= 5
        or len(read_tools) != len(set(read_tools))
        or any(tool not in _ACTIVE_BINDING_READ_TOOLS for tool in read_tools)
    ):
        raise VerificationError("active binding read-tool allowlist is invalid")
    return observed, tuple(read_tools)


def _operator_signer_arguments(arguments: list[str]) -> dict[str, str]:
    valued = {
        "--device-id",
        "--human-principal-id",
        "--manifest",
        "--operation",
        "--output",
        "--private-key-file",
        "--ttl-seconds",
    }
    required = valued - {"--ttl-seconds"}
    observed: dict[str, str] = {}
    index = 0
    while index < len(arguments):
        raw = arguments[index]
        if raw.startswith("--") and "=" in raw:
            option, value = raw.split("=", 1)
            index += 1
        else:
            option = raw
            if option not in valued or index + 1 >= len(arguments):
                raise VerificationError("operator signer has an unsupported argument")
            value = arguments[index + 1]
            index += 2
        if option not in valued or not value or option in observed:
            raise VerificationError("operator signer has an unsupported or repeated option")
        observed[option] = value
    if not required.issubset(observed):
        raise VerificationError("operator signer is missing a required option")
    if observed["--operation"] not in _OPERATOR_SIGNER_OPERATIONS:
        raise VerificationError("operator signer operation is outside the reviewed allowlist")
    if observed["--human-principal-id"] != "human:tobias":
        raise VerificationError("operator signer human principal is not the reviewed operator")
    for option in ("--human-principal-id", "--device-id"):
        value = observed[option]
        if (
            len(value) > 254
            or value != value.strip()
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]*", value) is None
        ):
            raise VerificationError("operator signer identity is invalid")
    ttl = observed.get("--ttl-seconds", "300")
    if not ttl.isdigit() or not 1 <= int(ttl) <= 300:
        raise VerificationError("operator signer TTL is outside 1..300")
    return observed


def _verify_operator_data_root(
    operator_data_root: Path,
    *,
    label: str,
    trust_root: Path,
    repo: Path,
    runtime_root: Path,
    operator_prefix: Path,
    environment: dict[str, str],
) -> Path:
    operator_data_root = _absolute_normalized(operator_data_root, label)
    root_fd = _open_directory_chain(operator_data_root, label)
    try:
        marker = os.fstat(root_fd)
        if marker.st_uid != os.getuid() or stat.S_IMODE(marker.st_mode) != 0o700:
            raise VerificationError(f"{label} must be current-owner mode 0700")
    finally:
        os.close(root_fd)
    protected_roots = [
        repo,
        runtime_root,
        operator_prefix,
        trust_root,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
    ]
    credential_root = environment.get("AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT")
    if credential_root:
        protected_roots.append(Path(credential_root))
    _require_disjoint_trust_root(operator_data_root, *protected_roots)
    return operator_data_root


def _verify_active_binding_paths(
    arguments: list[str],
    *,
    operator_data_root: Path,
    trust_root: Path,
    repo: Path,
    runtime_root: Path,
    operator_prefix: Path,
    environment: dict[str, str],
) -> None:
    observed, _read_tools = _active_binding_arguments(arguments)
    operator_data_root = _verify_operator_data_root(
        operator_data_root,
        label="active binding operator data root",
        trust_root=trust_root,
        repo=repo,
        runtime_root=runtime_root,
        operator_prefix=operator_prefix,
        environment=environment,
    )
    output_root = operator_data_root / "active-bindings"
    root_fd = _open_directory_chain(output_root, "active binding output root")
    try:
        marker = os.fstat(root_fd)
        if marker.st_uid != os.getuid() or stat.S_IMODE(marker.st_mode) != 0o700:
            raise VerificationError("active binding output root must be current-owner mode 0700")
        output = _absolute_normalized(Path(observed["--output"]), "active binding output")
        if output.parent != output_root or output.name in {"", ".", ".."}:
            raise VerificationError("active binding output must be a direct operator data child")
        try:
            os.stat(output.name, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise VerificationError("active binding output must not already exist")
        environment["AGENTIC_VERIFIED_ACTIVE_BINDING_OUTPUT_ROOT"] = os.fspath(output_root)
        environment["AGENTIC_VERIFIED_ACTIVE_BINDING_OUTPUT_ROOT_IDENTITY"] = (
            _mutable_directory_marker(marker)
        )
    finally:
        os.close(root_fd)


def _verify_operator_signer_paths(
    arguments: list[str],
    *,
    operator_data_root: Path,
    trust_root: Path,
    repo: Path,
    runtime_root: Path,
    operator_prefix: Path,
    environment: dict[str, str],
) -> None:
    observed = _operator_signer_arguments(arguments)
    operator_data_root = _verify_operator_data_root(
        operator_data_root,
        label="operator signer data root",
        trust_root=trust_root,
        repo=repo,
        runtime_root=runtime_root,
        operator_prefix=operator_prefix,
        environment=environment,
    )

    config_root = operator_data_root / "config"
    secrets_root = operator_data_root / "secrets"
    output_root = operator_data_root / "operator-authorizations"
    for path, label in (
        (config_root, "operator signer config root"),
        (secrets_root, "operator signer secrets root"),
        (output_root, "operator signer authorization root"),
    ):
        descriptor = _open_directory_chain(path, label)
        try:
            marker = os.fstat(descriptor)
            if marker.st_uid != os.getuid() or stat.S_IMODE(marker.st_mode) != 0o700:
                raise VerificationError(f"{label} must be current-owner mode 0700")
        finally:
            os.close(descriptor)

    manifest = _absolute_normalized(Path(observed["--manifest"]), "operator manifest")
    private_key = _absolute_normalized(Path(observed["--private-key-file"]), "operator private key")
    output = _absolute_normalized(Path(observed["--output"]), "operator signer output")
    if (
        manifest.parent != config_root
        or private_key.parent != secrets_root
        or output.parent != output_root
    ):
        raise VerificationError(
            "operator signer paths must be direct children of their fixed data subroots"
        )
    config_fd = _open_directory_chain(config_root, "operator signer config root")
    try:
        _read_regular_at(
            config_fd,
            manifest.name,
            manifest,
            max_bytes=4 * 1024 * 1024,
        )
    finally:
        os.close(config_fd)
    secrets_fd = _open_directory_chain(secrets_root, "operator signer secrets root")
    try:
        private_marker = os.stat(private_key.name, dir_fd=secrets_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(private_marker.st_mode)
            or private_marker.st_uid != os.getuid()
            or stat.S_IMODE(private_marker.st_mode) != 0o600
            or private_marker.st_nlink != 1
        ):
            raise VerificationError("operator private key must be owner-only mode 0600")
        _read_regular_at(
            secrets_fd,
            private_key.name,
            private_key,
            max_bytes=16 * 1024,
        )
    finally:
        os.close(secrets_fd)

    output_fd = _open_directory_chain(output_root, "operator signer output root")
    try:
        marker = os.fstat(output_fd)
        if marker.st_uid != os.getuid() or stat.S_IMODE(marker.st_mode) != 0o700:
            raise VerificationError("operator signer output root must be current-owner mode 0700")
        try:
            os.stat(output.name, dir_fd=output_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise VerificationError("operator signer output must not already exist")
    finally:
        os.close(output_fd)


def _worker_environment_argument(arguments: list[str]) -> Path:
    base = arguments[:-1] if len(arguments) == 3 and arguments[-1] == "--delivery-stdin" else arguments
    return _daemon_environment_argument(base, "pilot worker")


def _daemon_environment_argument(arguments: list[str], label: str) -> Path:
    if len(arguments) != 2 or arguments[0] != "--environment-file":
        raise VerificationError(f"{label} requires exactly --environment-file ABSOLUTE_PATH")
    return _absolute_normalized(Path(arguments[1]), f"{label} environment file")


def _read_worker_environment(path: Path, credential_root: Path) -> dict[str, str]:
    return _read_daemon_environment(
        path,
        credential_root,
        label="pilot worker",
        keys=_WORKER_ENVIRONMENT_KEYS,
        optional_keys=_OPTIONAL_WORKER_ENVIRONMENT_KEYS,
    )


def _read_daemon_environment(
    path: Path,
    credential_root: Path,
    *,
    label: str,
    keys: set[str],
    optional_keys: set[str],
    expected_root_identity: str | None = None,
) -> dict[str, str]:
    if path.parent != credential_root:
        raise VerificationError(
            f"{label} environment must be a direct governance credential-root child"
        )
    root_fd = _open_directory_chain(credential_root, f"{label} credential root")
    try:
        if (
            expected_root_identity is not None
            and _mutable_directory_marker(os.fstat(root_fd)) != expected_root_identity
        ):
            raise VerificationError(f"{label} credential root changed after verification")
        marker = os.stat(path.name, dir_fd=root_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(marker.st_mode)
            or marker.st_uid != os.getuid()
            or stat.S_IMODE(marker.st_mode) != 0o600
            or marker.st_nlink != 1
        ):
            raise VerificationError(f"{label} environment must be owner-only mode 0600")
        content = _read_regular_at(
            root_fd,
            path.name,
            path,
            max_bytes=64 * 1024,
        )
        if _config_marker(marker) != _config_marker(
            os.stat(path.name, dir_fd=root_fd, follow_symlinks=False)
        ):
            raise VerificationError(f"{label} environment changed while reading")
    finally:
        os.close(root_fd)
    try:
        text = content.decode("utf-8", "strict")
    except UnicodeError as exc:
        raise VerificationError(f"{label} environment is not UTF-8") from exc
    values: dict[str, str] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise VerificationError(f"{label} environment has an ambiguous line")
        key, value = line.split("=", 1)
        if (
            key not in keys
            or key in values
            or not value
            or value != value.strip()
            or len(value) > 8192
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise VerificationError(f"{label} environment has an invalid entry")
        values[key] = value
    required = keys - optional_keys
    if not required.issubset(values):
        raise VerificationError(f"{label} environment is incomplete")
    return values


def _require_external_worker_path(path: Path, label: str, roots: tuple[Path, ...]) -> Path:
    path = _absolute_normalized(path, label)
    for root in roots:
        try:
            path.relative_to(root)
        except ValueError:
            continue
        raise VerificationError(f"{label} must be outside repository and trust roots")
    return path


def _configure_worker_environment(
    arguments: list[str],
    *,
    repo: Path,
    runtime_root: Path,
    operator_prefix: Path,
    trust_root: Path,
    lock: dict[str, Any],
    environment: dict[str, str],
) -> None:
    credential_root = Path(environment["AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT"])
    worker_file = _worker_environment_argument(arguments)
    values = _read_worker_environment(worker_file, credential_root)
    runtime_profile = _runtime_profile(lock)
    docker = _profile_tool(runtime_root, runtime_profile["tools"]["docker"], "trusted Docker")
    expected = {
        "AGENTIC_DOCKER_EXECUTABLE": os.fspath(docker),
        "AGENTIC_DOCKER_SHA256": runtime_profile["tools"]["docker"]["sha256"],
        "AGENTIC_GIT_EXECUTABLE": environment["AGENTIC_GIT_EXECUTABLE"],
        "AGENTIC_GIT_SHA256": runtime_profile["tools"]["git"]["sha256"],
        "AGENTIC_GOVERNANCE_TOKEN_FILE": environment["AGENTIC_GOVERNANCE_TOKEN_FILE"],
        "AGENTIC_GOVERNANCE_URL": environment["AGENTIC_GOVERNANCE_URL"],
        "AGENTIC_WORKER_AUTHOR_EMAIL": environment["GIT_AUTHOR_EMAIL"],
        "AGENTIC_WORKER_AUTHOR_NAME": environment["GIT_AUTHOR_NAME"],
        "AGENTIC_WORKER_REPOSITORY": os.fspath(repo),
    }
    if any(values.get(key) != value for key, value in expected.items()):
        raise VerificationError("pilot worker environment differs from launcher bindings")
    if values["AGENTIC_WORKER_ROLE"] not in {
        "adjudicator",
        "correctness",
        "integration",
        "monitor",
        "rollback",
        "security",
    }:
        raise VerificationError("pilot worker role is outside the reviewed allowlist")
    if (values["AGENTIC_WORKER_ROLE"] == "rollback") != (
        "AGENTIC_ROLLBACK_GIT_TOKEN_FILE" in values
    ):
        raise VerificationError("pilot worker rollback credential does not match its role")
    try:
        command = json.loads(values["AGENTIC_WORKER_VERIFICATION_COMMAND_JSON"])
    except json.JSONDecodeError as exc:
        raise VerificationError("pilot worker verification command is not JSON") from exc
    if (
        not isinstance(command, list)
        or not 1 <= len(command) <= 64
        or any(not isinstance(value, str) or not value or len(value) > 4096 for value in command)
    ):
        raise VerificationError("pilot worker verification command is invalid")

    protected_roots = (
        repo,
        runtime_root,
        operator_prefix,
        trust_root,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
    )
    path_keys = {
        "AGENTIC_GIT_READ_TOKEN_FILE",
        "AGENTIC_MODEL_API_KEY_FILE",
        "AGENTIC_MODEL_USAGE_LEDGER_FILE",
        "AGENTIC_POLICY_BUNDLE_FILE",
        "AGENTIC_POLICY_EVIDENCE_KEY_FILE",
        "AGENTIC_ROLLBACK_GIT_TOKEN_FILE",
        "AGENTIC_WORKER_ATTESTATION_KEY_FILE",
        "AGENTIC_WORKER_CATALOG_FILE",
        "AGENTIC_WORKER_LOCK_FILE",
    }
    for key in path_keys.intersection(values):
        _require_external_worker_path(Path(values[key]), key, protected_roots)

    temporary = environment.get("TMPDIR")
    if not temporary:
        raise VerificationError("pilot worker requires an explicit trusted TMPDIR")
    temporary_root = _absolute_normalized(Path(temporary), "pilot worker TMPDIR")
    temporary_fd = _open_directory_chain(temporary_root, "pilot worker TMPDIR")
    try:
        marker = os.fstat(temporary_fd)
        if marker.st_uid != os.getuid() or stat.S_IMODE(marker.st_mode) != 0o700:
            raise VerificationError("pilot worker TMPDIR must be current-owner mode 0700")
    finally:
        os.close(temporary_fd)
    _require_disjoint_trust_root(temporary_root, *protected_roots, credential_root)

    for key in ("HOME", "AGENT_CONTINUITY_HOME", "AGENT_ID", "AGENT_RUNTIME"):
        environment.pop(key, None)
    environment.update(values)


def _configure_watcher_environment(
    arguments: list[str],
    *,
    repo: Path,
    runtime_root: Path,
    operator_prefix: Path,
    trust_root: Path,
    environment: dict[str, str],
) -> None:
    credential_root = Path(environment["AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT"])
    values = _read_daemon_environment(
        _daemon_environment_argument(arguments, "pilot watcher"),
        credential_root,
        label="pilot watcher",
        keys=_WATCHER_ENVIRONMENT_KEYS,
        optional_keys=_OPTIONAL_WATCHER_ENVIRONMENT_KEYS,
        expected_root_identity=environment["AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT_IDENTITY"],
    )
    expected = {
        "AGENTIC_GOVERNANCE_URL": environment["AGENTIC_GOVERNANCE_URL"],
        "AGENTIC_GOVERNANCE_TOKEN_FILE": environment["AGENTIC_GOVERNANCE_TOKEN_FILE"],
        "AGENTIC_WORKER_REPOSITORY": os.fspath(repo),
        "AGENTIC_WORKER_AUTHOR_NAME": environment["GIT_AUTHOR_NAME"],
        "AGENTIC_WORKER_AUTHOR_EMAIL": environment["GIT_AUTHOR_EMAIL"],
    }
    if any(values[key] != value for key, value in expected.items()):
        raise VerificationError("pilot watcher environment differs from launcher bindings")
    if values["AGENTIC_WATCHER_RUNTIME"] not in {"claude", "codex"}:
        raise VerificationError("pilot watcher runtime is unsupported")
    if values.get("AGENTIC_WATCHER_ASSIGNMENT_DELIVERY", "false") not in {"true", "false"}:
        raise VerificationError("pilot watcher assignment delivery must be true or false")
    for key, minimum, maximum in (
        ("AGENTIC_WATCHER_POLL_SECONDS", 5, 300),
        ("AGENTIC_WATCHER_WAKE_TIMEOUT_SECONDS", 1, 3600),
    ):
        if key in values:
            try:
                valid = minimum <= int(values[key]) <= maximum
            except ValueError:
                valid = False
            if not valid:
                raise VerificationError("pilot watcher interval is outside its bounds")
    try:
        command = json.loads(values["AGENTIC_WATCHER_WAKE_COMMAND_JSON"])
    except json.JSONDecodeError as exc:
        raise VerificationError("pilot watcher wake command is not JSON") from exc
    if (
        not isinstance(command, list)
        or not 1 <= len(command) <= 64
        or any(
            not isinstance(value, str)
            or not value
            or len(value) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            for value in command
        )
    ):
        raise VerificationError("pilot watcher wake command is invalid")
    _absolute_normalized(Path(command[0]), "pilot watcher wake executable")

    protected = (
        repo,
        runtime_root,
        operator_prefix,
        trust_root,
        credential_root,
        Path(environment["AGENTIC_VERIFIED_GIT_DIR"]),
        Path(environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]),
    )
    mutable_roots = []
    for value, label in (
        (values["AGENTIC_WATCHER_JOURNAL_ROOT"], "pilot watcher journal"),
        (environment.get("TMPDIR", ""), "pilot watcher TMPDIR"),
    ):
        path = _absolute_normalized(Path(value), label)
        descriptor = _open_directory_chain(path, label)
        try:
            marker = os.fstat(descriptor)
            if marker.st_uid != os.getuid() or stat.S_IMODE(marker.st_mode) != 0o700:
                raise VerificationError(f"{label} must be current-owner mode 0700")
        finally:
            os.close(descriptor)
        _require_disjoint_trust_root(path, *protected, *mutable_roots)
        mutable_roots.append(path)
    for key in ("HOME", "AGENT_CONTINUITY_HOME", "AGENT_ID", "AGENT_RUNTIME"):
        environment.pop(key, None)
    environment.update(values)


_REVIEW_WORKFLOW_ROLES = {
    "prepare": ("reviewer", "reader"),
    "publish": ("reviewer", "reader", "coordinator"),
    "integrate": ("reviewer", "reader", "coordinator"),
    "observe": ("reader",),
}


def _review_workflow_arguments(arguments: list[str]) -> dict[str, str]:
    """Closed operation/credential grammar, before importing the workflow."""
    if (not arguments or not isinstance(arguments[0], str)
            or arguments[0] not in _REVIEW_WORKFLOW_ROLES):
        raise VerificationError("invalid-operation")
    operation = arguments[0]
    required = {"--repo", "--request-file", "--request-sha256", "--receipt"}
    required.update(f"--{role}-key-file" for role in _REVIEW_WORKFLOW_ROLES[operation])
    if len(arguments) != 1 + 2 * len(required):
        raise VerificationError("invalid-options")
    values = {"operation": operation}
    for index in range(1, len(arguments), 2):
        option, value = arguments[index:index + 2]
        if (not isinstance(option, str) or option not in required or option in values
                or not isinstance(value, str) or not value or value.startswith("-")):
            raise VerificationError("invalid-options")
        values[option] = value
    if set(values) != required | {"operation"}:
        raise VerificationError("invalid-options")
    if re.fullmatch(r"[0-9a-f]{64}", values["--request-sha256"]) is None:
        raise VerificationError("invalid-request-digest")
    for option in required - {"--request-sha256"}:
        raw = values[option]
        try:
            path = _absolute_normalized(Path(raw), "workflow path")
        except (ValueError, OSError, VerificationError):
            raise VerificationError("invalid-path") from None
        if str(path) != raw:
            raise VerificationError("invalid-path")
    return values


def _coordinator_comment_arguments(arguments: list[str]) -> dict[str, str]:
    """One exact grammar shared by the pre-import launcher and verified child."""
    required = {"--repo", "--intent-file", "--intent-sha256", "--body-file", "--key-file"}
    if not arguments or arguments[0] not in {"publish", "observe"}:
        raise VerificationError("coordinator comment requires publish or observe")
    values = {"operation": arguments[0]}
    if arguments[0] == "observe":
        required.add("--comment-id")
    if len(arguments) != 1 + 2 * len(required):
        raise VerificationError("coordinator comment requires exact explicit options")
    for index in range(1, len(arguments), 2):
        option, value = arguments[index:index + 2]
        if option not in required or option in values or not value or value.startswith("--"):
            raise VerificationError("coordinator comment option is duplicate or unsupported")
        values[option] = value
    if set(values) != required | {"operation"}:
        raise VerificationError("coordinator comment options are incomplete")
    for option in ("--repo", "--intent-file", "--body-file", "--key-file"):
        _absolute_normalized(Path(values[option]), "coordinator comment path")
    if re.fullmatch(r"[0-9a-f]{64}", values["--intent-sha256"]) is None:
        raise VerificationError("coordinator comment requires a full intent SHA-256")
    if "--comment-id" in values and re.fullmatch(r"[1-9][0-9]{0,19}", values["--comment-id"]) is None:
        raise VerificationError("coordinator comment identifier is invalid")
    return values


def _coordinator_pr_arguments(arguments: list[str]) -> dict[str, str]:
    """One exact grammar shared by the pre-import launcher and verified child."""
    required = {"--repo", "--intent-file", "--intent-sha256", "--body-file", "--key-file"}
    if not arguments or arguments[0] not in {"create", "observe"}:
        raise VerificationError("coordinator PR requires create or observe")
    values = {"operation": arguments[0]}
    if arguments[0] == "observe":
        required.add("--pr-number")
    if len(arguments) != 1 + 2 * len(required):
        raise VerificationError("coordinator PR requires exact explicit options")
    for index in range(1, len(arguments), 2):
        option, value = arguments[index:index + 2]
        if option not in required or option in values or not value or value.startswith("-"):
            raise VerificationError("coordinator PR option is duplicate or unsupported")
        values[option] = value
    if set(values) != required | {"operation"}:
        raise VerificationError("coordinator PR options are incomplete")
    for option in ("--repo", "--intent-file", "--body-file", "--key-file"):
        _absolute_normalized(Path(values[option]), "coordinator PR path")
    if re.fullmatch(r"[0-9a-f]{64}", values["--intent-sha256"]) is None:
        raise VerificationError("coordinator PR requires a full intent SHA-256")
    if "--pr-number" in values and re.fullmatch(r"[1-9][0-9]{0,9}", values["--pr-number"]) is None:
        raise VerificationError("coordinator PR number is invalid")
    return values


def _strict_options(
    command: str,
    arguments: list[str],
    start: int,
    valued: frozenset[str],
    flags: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Read options from ``arguments[start:]``, each at most once.

    Stricter than click on purpose: the parent reads --remote to choose which
    repository to mint for, so a repeated option (click keeps the last, the
    parent the first) or an unknown one is refused rather than interpreted.
    Both `--opt value` and `--opt=value` are accepted; a flag takes no value.
    """
    values: dict[str, str] = {}
    index = start
    while index < len(arguments):
        token = arguments[index]
        option, inline, value = token.partition("=")
        if option in flags and not inline:
            if option in values:
                raise VerificationError(f"{command} option is repeated: {option}")
            values[option] = ""
            index += 1
            continue
        if option not in valued:
            raise VerificationError(f"{command} has an unsupported argument")
        if option in values:
            raise VerificationError(f"{command} option is repeated: {option}")
        if not inline:
            if index + 1 >= len(arguments):
                raise VerificationError(f"{command} option has no value: {option}")
            value = arguments[index + 1]
            index += 1
        if value.startswith("--"):
            raise VerificationError(f"{command} option has no value: {option}")
        values[option] = value
        index += 1
    return values


def _require_valid_remote(command: str, values: dict[str, str]) -> None:
    if "--remote" in values and (
        _CLAIM_AUTHORITY_REMOTE_NAME_PATTERN.fullmatch(values["--remote"]) is None
    ):
        raise VerificationError(f"{command} names an invalid remote")


def _claim_arguments(arguments: list[str]) -> dict[str, str]:
    """Exact `claim <repo> [--remote <name>] [--task-id <id> | --resume <id>]`.

    Both phases (prepare, and --resume publication) go through the same
    grammar, so the --remote the parent mints for is the one click acts on.
    """
    values = _strict_options(
        "claim", arguments, 2, frozenset({"--remote", "--task-id", "--resume"})
    )
    _require_valid_remote("claim", values)
    for option in ("--task-id", "--resume"):
        if option in values and re.fullmatch(r"[0-9]{4}", values[option]) is None:
            raise VerificationError(f"claim {option} must be a four-digit task id")
    if "--task-id" in values and "--resume" in values:
        raise VerificationError("claim --task-id cannot be combined with --resume")
    return values


def _complete_arguments(arguments: list[str]) -> dict[str, str]:
    """Exact `complete <repo> <id> [--remote <name>] [--resume]`, both phases."""
    if len(arguments) < 3 or re.fullmatch(r"[0-9]{4}", arguments[2]) is None:
        raise VerificationError("complete requires <repo> and a four-digit task id")
    values = _strict_options(
        "complete", arguments, 3, frozenset({"--remote"}), frozenset({"--resume"})
    )
    _require_valid_remote("complete", values)
    return values


def _list_arguments(arguments: list[str]) -> dict[str, str]:
    """Exact `list <repo> [--status <value>] [--remote <name>]`."""
    values = _strict_options("list", arguments, 2, frozenset({"--status", "--remote"}))
    _require_valid_remote("list", values)
    return values


def _abandon_arguments(arguments: list[str]) -> dict[str, str]:
    """Exact `abandon <repo> <id> --remote <name> (--reason <text> | --resume)`.

    The reason obeys the CLI's own rule, as one argv token.
    """
    if len(arguments) < 3 or re.fullmatch(r"[0-9]{4}", arguments[2]) is None:
        raise VerificationError("abandon requires <repo> and a four-digit task id")
    values = _strict_options(
        "abandon", arguments, 3, frozenset({"--remote", "--reason"}), frozenset({"--resume"})
    )
    if "--remote" not in values:
        raise VerificationError("abandon requires an explicit --remote")
    _require_valid_remote("abandon", values)
    if "--resume" in values:
        if "--reason" in values:
            raise VerificationError(
                "abandon --resume publishes the prepared reason; --reason is refused"
            )
        return values
    reason = values.get("--reason")
    if reason is None or not reason.strip():
        raise VerificationError("abandon requires a non-empty --reason")
    if any(ord(char) < 32 or ord(char) == 127 for char in reason):
        raise VerificationError("abandon --reason must be a single line without control characters")
    if len(reason.strip()) > _MAX_ABANDON_REASON_CHARS:
        raise VerificationError(
            f"abandon --reason must be at most {_MAX_ABANDON_REASON_CHARS} characters"
        )
    return values


# Commands whose whole argv the launcher parses itself, before verify or mint.
_STRICT_GRAMMARS: dict[str, Callable[[list[str]], dict[str, str]]] = {
    "abandon": _abandon_arguments,
    "claim": _claim_arguments,
    "complete": _complete_arguments,
    "list": _list_arguments,
}


def _continuity_root_from_environment() -> Path:
    """The continuity root the child will use, from the HOME this launcher forwards.

    The forge key-scheme marker is root-wide, so activation binds one root
    explicitly: the canonical ``$HOME/.agents/continuity``. An
    AGENT_CONTINUITY_HOME naming any other root would split the stores.
    """
    home = os.environ.get("HOME", "")
    if not home or not os.path.isabs(home):
        raise VerificationError("key-scheme activation requires an absolute HOME")
    root = Path(home) / ".agents" / "continuity"
    override = os.environ.get("AGENT_CONTINUITY_HOME")
    if override is not None and Path(override) != root:
        raise VerificationError(
            "key-scheme activation refuses an AGENT_CONTINUITY_HOME other than "
            "$HOME/.agents/continuity"
        )
    return root


def _key_scheme_arguments(arguments: list[str], repo: Path) -> dict[str, str]:
    """Admit exactly ``key-scheme enable --repo REPO --root ROOT`` (task 0091).

    Each option once, as ``--opt value`` or ``--opt=value``; no help,
    abbreviation, separator or trailing argument. REPO is the verified
    --repo and ROOT the canonical continuity root of the forwarded HOME.
    Parsed before any import, verification side effect or child.
    """
    if arguments[:2] != ["key-scheme", "enable"]:
        raise VerificationError("key-scheme admits only: key-scheme enable --repo --root")
    values: dict[str, str] = {}
    index = 2
    while index < len(arguments):
        option, separator, inline = arguments[index].partition("=")
        if option not in {"--repo", "--root"}:
            raise VerificationError("key-scheme enable has an unsupported argument")
        if option in values:
            raise VerificationError(f"key-scheme enable option is repeated: {option}")
        if separator:
            value = inline
            index += 1
        else:
            if index + 1 >= len(arguments):
                raise VerificationError(f"key-scheme enable option has no value: {option}")
            value = arguments[index + 1]
            index += 2
        if not value or value.startswith("-"):
            raise VerificationError(f"key-scheme enable option has no value: {option}")
        values[option] = value
    if set(values) != {"--repo", "--root"}:
        raise VerificationError("key-scheme enable requires --repo and --root")
    if values["--repo"] != os.fspath(repo):
        raise VerificationError("key-scheme --repo must equal the verified absolute --repo")
    if values["--root"] != os.fspath(_continuity_root_from_environment()):
        raise VerificationError("key-scheme --root must be $HOME/.agents/continuity")
    return values


# Installed payload under ~/.agents -> the verified package file it must equal.
_ACTIVATION_PAYLOADS = (
    (("lib", "agentic-continuity.py"), ("continuity.py",), "continuity"),
    (("lib", "agentic-comms-protocol.py"), ("comms_protocol.py",), "comms_protocol"),
    (("bin", "agentic-status"), ("resources", "agentic-status"), "status"),
)
_MAX_ACTIVATION_RECORD_BYTES = 1024 * 1024
# The sync writes the intent and starts the launcher at once; verification of
# the wheel and runtime fits well inside this window.
_MAX_ACTIVATION_INTENT_AGE = timedelta(minutes=30)


def _regular_file_bytes(path: Path, limit: int, label: str) -> bytes:
    """Read a bounded regular file without following a final symlink."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise VerificationError(f"key-scheme activation: {label} is unreadable") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > limit:
            raise VerificationError(
                f"key-scheme activation: {label} is not a bounded regular file"
            )
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            return handle.read(limit + 1)
    finally:
        os.close(descriptor)


def _require_activation_preconditions(
    site_root: Path, arguments: list[str], repo: Path, release_lock: Path
) -> None:
    """Refuse key-scheme enable unless the home runs this release's readers.

    After verification and before any child: the installed continuity and
    comms payloads and the status reader must equal the verified package's
    bytes, and the newest activation intent written by the sync must still
    be pending, for this repository and root, with these payload digests and
    this release lock. A key-scheme enable outside that orchestration, or
    against a home still holding older readers, never reaches the marker.
    """
    values = _key_scheme_arguments(arguments, repo)
    root = Path(values["--root"])
    agents = root.parent
    digests: dict[str, str] = {}
    for installed, packaged, name in _ACTIVATION_PAYLOADS:
        expected = _regular_file_bytes(
            site_root.joinpath("agentic_task", *packaged), _MAX_WHEEL_BYTES, f"package {name}"
        )
        actual = _regular_file_bytes(
            agents.joinpath(*installed), _MAX_WHEEL_BYTES, f"installed {name}"
        )
        if actual != expected:
            raise VerificationError(
                f"key-scheme activation: installed {name} differs from the verified release"
            )
        digests[name] = hashlib.sha256(actual).hexdigest()
    records = root / "migration" / "activations"
    try:
        names = sorted(entry.name for entry in os.scandir(records))
    except OSError as exc:
        raise VerificationError("key-scheme activation: no activation intent record") from exc
    intents = [name for name in names if name.endswith("-intent.json")]
    if not intents:
        raise VerificationError("key-scheme activation: no activation intent record")
    newest = intents[-1]
    if newest.removesuffix("-intent.json") + "-outcome.json" in names:
        raise VerificationError("key-scheme activation: the newest intent already has an outcome")
    try:
        intent = json.loads(
            _regular_file_bytes(records / newest, _MAX_ACTIVATION_RECORD_BYTES, "intent record")
        )
    except ValueError as exc:
        raise VerificationError("key-scheme activation: intent record is not JSON") from exc
    release_digest = hashlib.sha256(
        _regular_file_bytes(release_lock, _MAX_LOCK_BYTES, "release lock")
    ).hexdigest()
    installation = intent.get("installation") if isinstance(intent, dict) else None
    try:
        recorded = datetime.fromisoformat(str(intent.get("recorded_at")))
    except (AttributeError, ValueError):
        recorded = None
    now = datetime.now(timezone.utc)
    if (
        recorded is None
        or recorded.tzinfo is None
        or recorded > now + timedelta(seconds=60)
        or now - recorded > _MAX_ACTIVATION_INTENT_AGE
    ):
        # A pending intent left by a sync that died must not authorize a later
        # direct launcher run, nor may a clock step back make it look fresh.
        raise VerificationError("key-scheme activation: the pending intent is not recent")
    if not (
        isinstance(intent, dict)
        and intent.get("kind") == "forge-key-activation"
        and intent.get("status") == "intent"
        and intent.get("repo") == os.fspath(repo)
        and intent.get("root") == os.fspath(root)
        and intent.get("release_lock_sha256") == release_digest
        and isinstance(installation, dict)
        and installation.get("payload_sha256") == digests
    ):
        raise VerificationError(
            "key-scheme activation: the pending intent does not bind this repository, root, "
            "release and installed payloads"
        )


def _require_bound_repo(
    tool: str, arguments: list[str], repo: Path, trust_root: Path | None = None
) -> bool:
    """Allow only an explicit, repository-bound verified command grammar."""
    if tool == "verify":
        if arguments:
            raise VerificationError("verify does not accept child command arguments")
        return False
    if tool == "agentic-pilot-watcher":
        _daemon_environment_argument(arguments, "pilot watcher")
        return True
    if tool == "agentic-claim-authority-mint":
        # The mint step is an operator-profile entrypoint so the lock's
        # one-profile-per-entrypoint matrix stays exact, but the launcher runs
        # it only internally (§5): its stdout is the parent's private pipe.
        raise VerificationError(
            "agentic-claim-authority-mint runs only as the launcher's internal mint step"
        )
    if tool == "agentic-review-workflow":
        if arguments == ["--help"]:
            return False
        values = _review_workflow_arguments(arguments)
        if values["--repo"] != os.fspath(repo):
            raise VerificationError("review workflow repository differs from verified --repo")
        return False
    if not arguments:
        raise VerificationError("verified dispatch requires an explicit command")
    if arguments[0] in {"-h", "--help"}:
        if tool == "agentic-coordinator-comment" and len(arguments) != 1:
            raise VerificationError("coordinator comment help accepts no other arguments")
        if tool == "agentic-coordinator-pr" and len(arguments) != 1:
            raise VerificationError("coordinator PR help accepts no other arguments")
        return False
    if tool == "agentic-coordinator-comment":
        values = _coordinator_comment_arguments(arguments)
        if values["--repo"] != os.fspath(repo):
            raise VerificationError("coordinator comment repository differs from verified --repo")
        return False
    if tool == "agentic-coordinator-pr":
        values = _coordinator_pr_arguments(arguments)
        if values["--repo"] != os.fspath(repo):
            raise VerificationError("coordinator PR repository differs from verified --repo")
        return False
    if tool == "agentic-active-binding":
        _active_binding_arguments(arguments)
        return True
    if tool == "agentic-operator-sign":
        _operator_signer_arguments(arguments)
        return False
    if tool == "agentic-pilot-worker":
        _worker_environment_argument(arguments)
        return True
    if tool == "agentic-policy-verify":
        if trust_root is None:
            raise VerificationError("policy verifier trust root binding is missing")
        _policy_verifier_arguments(arguments, trust_root)
        return False
    if tool == "agentic-task":
        if arguments == ["governance", "pre-write-hook"]:
            return True
        command = arguments[0]
        direct_service = {"adjudicate", "submit", "submit-prepare"}
        grouped_service = {
            "acceptance": {
                "capture-session",
                "record-provenance",
                "capture-service",
                "verify-online",
            },
            "approval": {"status"},
            "assignment": {"accept", "next"},
            "governance": {
                "audit",
                "claim",
                "handoff",
                "heartbeat",
                "message-read",
                "message-send",
                "release",
                "renew",
                "session-start",
                "session-stop",
                "takeover",
                "write",
            },
            "merge": {"authorize", "record"},
            "revert": {"propose", "signal"},
            "review": {"record"},
        }
        if command in direct_service:
            candidate = arguments[1] if len(arguments) > 1 else ""
            service_command = True
        elif (
            command in grouped_service
            and len(arguments) > 2
            and arguments[1] in grouped_service[command]
        ):
            candidate = arguments[2]
            service_command = True
        else:
            service_command = False
        # Repository-bound commands that never contact the governance service.
        # The local task-claim protocol (authority, claim, complete) and the
        # channel diagnostic (doctor) were added on 2026-09-16 [user-stated]:
        # with the pilot service parked they are the intended claim path, and
        # they must run through the verified runtime rather than a caller-PATH
        # tool. Admission here is the grammar only: a forwarded claim against a
        # private remote still needs the App-backed authority transport
        # specified separately, and until that ships it is local-only. Each
        # takes the repository as its first positional argument, so the
        # binding check below applies unchanged. `dryrun` stays outside
        # verified dispatch: it executes a caller-supplied test command and is
        # not a coordination operation. `abandon` (task 0087) ends a claim like
        # `complete`. `abandon`, `claim`, `complete` and `list` have the exact
        # grammars in _STRICT_GRAMMARS (tasks 0087, 0093, 0094), checked here
        # before verify.
        positions: dict[str, int] = {
            "abandon": 1,
            "authority": 1,
            "claim": 1,
            "complete": 1,
            "doctor": 1,
            "init": 1,
            "list": 1,
            "uninit": 1,
        }
        if service_command:
            pass
        elif command == "comms" and len(arguments) == 3 and arguments[1] == "status":
            # Observation only: never admit a whole comms command family.
            candidate = arguments[2]
        elif command == "receipt" and len(arguments) > 2 and arguments[1] == "materialize":
            candidate = arguments[2]
        elif command in positions and len(arguments) > positions[command]:
            candidate = arguments[positions[command]]
        else:
            raise VerificationError(f"agentic-task command is outside verified dispatch: {command}")
        if candidate != os.fspath(repo):
            raise VerificationError(
                "coordination command repository must equal the verified absolute --repo"
            )
        if command in _STRICT_GRAMMARS:
            _STRICT_GRAMMARS[command](arguments)
        return service_command

    if tool != "agentic-continuity":
        raise VerificationError("unknown verified child tool")
    if arguments[:1] == ["key-scheme"]:
        _key_scheme_arguments(arguments, repo)
        return False
    command_options: dict[str, tuple[set[str], set[str]]] = {
        "checkpoint": (
            {"--repo", "--runtime", "--session", "--slug", "--mode", "--turn"},
            set(),
        ),
        "recall": ({"--repo", "--limit", "--since"}, set()),
        # Addressed tell (task 0082) is admitted in its exact form only (task
        # 0092): --to-runtime and --to-session together, --allow-offline only
        # alongside them, none repeated. Broadcast is unchanged.
        "tell": (
            {
                "--repo",
                "--runtime",
                "--session",
                "--message",
                "--ttl-seconds",
                "--to-runtime",
                "--to-session",
            },
            {"--allow-offline"},
        ),
        "handoff": ({"--repo"}, set()),
        "validate-handoff": ({"--repo"}, set()),
    }
    addressed_options = {"--to-runtime", "--to-session", "--allow-offline"}
    command = arguments[0]
    if command not in command_options:
        raise VerificationError(
            f"agentic-continuity command is outside verified dispatch: {command}"
        )
    valued, flags = command_options[command]
    repositories: list[str] = []
    addressed: list[str] = []
    index = 1
    while index < len(arguments):
        value = arguments[index]
        if value in flags:
            addressed.append(value)
            index += 1
            continue
        if value.startswith("--") and "=" in value:
            option, option_value = value.split("=", 1)
            if option not in valued or not option_value:
                raise VerificationError("continuity command has an unsupported option")
            if option in addressed_options:
                if option_value.startswith("--"):
                    raise VerificationError("continuity command option has no value")
                addressed.append(option)
            if option == "--repo":
                repositories.append(option_value)
            index += 1
            continue
        if value not in valued or index + 1 >= len(arguments):
            raise VerificationError("continuity command has an unsupported argument")
        option_value = arguments[index + 1]
        if option_value.startswith("--"):
            raise VerificationError("continuity command option has no value")
        if value in addressed_options:
            addressed.append(value)
        if value == "--repo":
            repositories.append(option_value)
        index += 2
    if repositories != [os.fspath(repo)]:
        raise VerificationError(
            "continuity command must contain exactly one verified absolute --repo"
        )
    if len(addressed) != len(set(addressed)):
        raise VerificationError("continuity tell recipient option is repeated")
    if ("--to-runtime" in addressed) != ("--to-session" in addressed):
        raise VerificationError("continuity tell requires --to-runtime with --to-session")
    if "--allow-offline" in addressed and "--to-runtime" not in addressed:
        raise VerificationError("continuity tell --allow-offline requires a recipient")
    return False


def _require_tool_install_profile(tool: str, install_profile: str) -> None:
    if install_profile not in _INSTALL_PROFILE_EXTRAS:
        raise VerificationError("verified install profile is unknown")
    expected = _LAUNCHER_TOOL_PROFILES.get(tool)
    if expected is not None and install_profile != expected:
        raise VerificationError(f"{tool} requires the {expected} install profile")


def main(argv: list[str] | None = None) -> int:
    raw_arguments = list(sys.argv[1:] if argv is None else argv)
    if raw_arguments[:1] == ["preflight"]:
        return _preflight(raw_arguments[1:])
    if raw_arguments[:1] == ["generate-lock"]:
        return _generate_lock(raw_arguments[1:])
    if raw_arguments[:1] == ["release-bundle"]:
        return _release_bundle(raw_arguments[1:])
    if raw_arguments[:1] == ["validate-release-inputs"]:
        return _validate_release_inputs(raw_arguments[1:])
    if raw_arguments[:1] == ["publish-profile-output"]:
        return _publish_profile_output(raw_arguments[1:])
    if raw_arguments[:1] == ["publish-service-input"]:
        return _publish_service_input(raw_arguments[1:])
    if raw_arguments[:1] == ["claim-authority"]:
        return _claim_authority_operation(raw_arguments[1:])
    args = _parser().parse_args(raw_arguments)
    forwarded = args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments
    try:
        _require_tool_install_profile(args.tool, args.install_profile)
        if args.tool in {"agentic-active-binding", "agentic-operator-sign"}:
            if args.operator_data_root is None:
                raise VerificationError(f"{args.tool} requires --operator-data-root")
        elif args.operator_data_root is not None:
            raise VerificationError(
                "--operator-data-root is accepted only for operator data commands"
            )
        service_command = _require_bound_repo(args.tool, forwarded, args.repo, args.trust_root)
        bootstrap = _is_bootstrap_request(args.tool, forwarded, args.repo)
        _require_previous_release_options(
            bootstrap, args.previous_trust_root, args.previous_release_lock
        )
        upgrade_options = {}
        if args.previous_trust_root is not None:
            upgrade_options = {
                "previous_trust_root": args.previous_trust_root,
                "previous_release_lock": args.previous_release_lock,
            }
        lock, environment = verify(
            args.repo,
            args.operator_prefix,
            args.runtime_root,
            args.git,
            args.author_name,
            args.author_email,
            args.wheel,
            args.trust_root,
            args.release_lock,
            bootstrap=bootstrap,
            install_profile=args.install_profile,
            **upgrade_options,
        )
        if args.tool == "agentic-continuity" and forwarded[:1] == ["key-scheme"]:
            _require_activation_preconditions(
                Path(environment["AGENTIC_VERIFIED_SITE_ROOT"]),
                forwarded,
                args.repo,
                args.release_lock,
            )
        _configure_governance_service(
            environment,
            service_command=service_command,
            trust_root=args.trust_root,
            runtime_root=args.runtime_root,
            operator_prefix=args.operator_prefix,
            repo=args.repo,
            governance_url=args.governance_url,
            credential_root=args.governance_credential_root,
            origin_file=args.governance_origin_file,
            token_file=args.governance_token_file,
        )
        claim_authority = _configure_claim_authority(
            environment,
            tool=args.tool,
            arguments=forwarded,
            service_command=service_command,
            app_id=args.claim_authority_app_id,
            installation_id=args.claim_authority_installation_id,
            key_file=args.claim_authority_key_file,
            operator_prefix=args.claim_authority_operator_prefix,
            repository_id=args.claim_authority_repository_id,
            trust_root=args.trust_root,
            runtime_root=args.runtime_root,
            coordination_prefix=args.operator_prefix,
            repo=args.repo,
            git=args.git,
            common_arguments=(
                "--repo",
                os.fspath(args.repo),
                "--operator-prefix",
                os.fspath(args.claim_authority_operator_prefix)
                if args.claim_authority_operator_prefix is not None
                else "",
                "--runtime-root",
                os.fspath(args.runtime_root),
                "--git",
                os.fspath(args.git),
                "--author-name",
                args.author_name,
                "--author-email",
                args.author_email,
                "--wheel",
                os.fspath(args.wheel),
                "--trust-root",
                os.fspath(args.trust_root),
                "--release-lock",
                os.fspath(args.release_lock),
            ),
        )
        if args.tool == "agentic-review-workflow":
            environment["AGENTIC_VERIFIED_WORKFLOW_ROOTS"] = json.dumps([
                os.fspath(args.repo), os.fspath(args.operator_prefix),
                os.fspath(args.runtime_root), os.fspath(args.trust_root),
                environment["AGENTIC_VERIFIED_GIT_DIR"],
                environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"],
            ])
        if args.tool == "agentic-coordinator-comment":
            # Only this verified operator dispatch creates the context. Ambient
            # AGENTIC_* values are excluded by _trusted_environment's allowlist.
            environment["AGENTIC_VERIFIED_COMMENT_ROOTS"] = json.dumps([
                os.fspath(args.repo), os.fspath(args.operator_prefix),
                os.fspath(args.runtime_root), os.fspath(args.trust_root),
                environment["AGENTIC_VERIFIED_GIT_DIR"],
                environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"],
            ])
        if args.tool == "agentic-coordinator-pr":
            # Generated only after verification; never inherited from the caller.
            environment["AGENTIC_VERIFIED_PR_ROOTS"] = json.dumps([
                os.fspath(args.repo), os.fspath(args.operator_prefix),
                os.fspath(args.runtime_root), os.fspath(args.trust_root),
                environment["AGENTIC_VERIFIED_GIT_DIR"],
                environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"],
            ])
        _configure_prewrite_binding(
            environment,
            enabled=_is_prewrite_dispatch(args.tool, forwarded),
            active_binding_file=args.active_binding_file,
            session_id=args.governance_session_id,
            task_id=args.governance_task_id,
            fencing_token=args.governance_fencing_token,
            repo=args.repo,
            trust_root=args.trust_root,
            runtime_root=args.runtime_root,
            operator_prefix=args.operator_prefix,
        )
        if args.tool == "agentic-active-binding":
            _verify_active_binding_paths(
                forwarded,
                operator_data_root=args.operator_data_root,
                trust_root=args.trust_root,
                repo=args.repo,
                runtime_root=args.runtime_root,
                operator_prefix=args.operator_prefix,
                environment=environment,
            )
        elif args.tool == "agentic-policy-verify":
            _verify_policy_verifier_paths(
                forwarded,
                trust_root=args.trust_root,
                repo=args.repo,
                runtime_root=args.runtime_root,
                operator_prefix=args.operator_prefix,
                environment=environment,
            )
        elif args.tool == "agentic-operator-sign":
            _verify_operator_signer_paths(
                forwarded,
                operator_data_root=args.operator_data_root,
                trust_root=args.trust_root,
                repo=args.repo,
                runtime_root=args.runtime_root,
                operator_prefix=args.operator_prefix,
                environment=environment,
            )
        elif args.tool == "agentic-pilot-worker":
            _configure_worker_environment(
                forwarded,
                repo=args.repo,
                runtime_root=args.runtime_root,
                operator_prefix=args.operator_prefix,
                trust_root=args.trust_root,
                lock=lock,
                environment=environment,
            )
        elif args.tool == "agentic-pilot-watcher":
            _configure_watcher_environment(
                forwarded,
                repo=args.repo,
                runtime_root=args.runtime_root,
                operator_prefix=args.operator_prefix,
                trust_root=args.trust_root,
                environment=environment,
            )
    except (OSError, UnicodeError, VerificationError) as exc:
        print(f"verified toolchain refused execution: {exc}", file=sys.stderr)
        return 1
    if args.tool == "verify":
        print(
            "operator wheel runtime verified: "
            f"multi-agentic {lock['package']['version']}; no coordination command ran"
        )
        return 0
    module = _LAUNCHER_MODULES[args.tool]
    site_root = Path(environment["AGENTIC_VERIFIED_SITE_ROOT"])
    expected_repository_lock = _canonical_lock_bytes(lock)
    environment["AGENTIC_VERIFIED_TOOLCHAIN_LOCK_B64"] = base64.b64encode(
        expected_repository_lock
    ).decode()
    bootstrap_code = _CHILD_BOOTSTRAP_CODE
    trusted_python = Path(environment["AGENTIC_VERIFIED_PYTHON"])
    if _regular_identity(trusted_python) != environment["AGENTIC_VERIFIED_PYTHON_IDENTITY"]:
        print("verified toolchain refused execution: operator Python changed", file=sys.stderr)
        return 1
    if args.tool in {"agentic-pilot-worker", "agentic-pilot-watcher"}:
        repository_fd = _open_directory_chain(args.repo, "pilot daemon repository")
        try:
            os.fchdir(repository_fd)
        finally:
            os.close(repository_fd)
        worker_argv = [
            os.fspath(trusted_python),
            "-I",
            "-S",
            "-B",
            "-X",
            f"pycache_prefix={_DISABLED_PYCACHE_PREFIX}",
            "-c",
            bootstrap_code,
            os.fspath(site_root),
            module,
        ]
        if args.tool == "agentic-pilot-worker" and forwarded[-1:] == ["--delivery-stdin"]:
            worker_argv.append("--delivery-stdin")
        try:
            os.execve(trusted_python, worker_argv, environment)
        except OSError as exc:
            print(
                f"verified toolchain refused execution: pilot daemon exec failed: {exc}",
                file=sys.stderr,
            )
            return 1
        print("verified toolchain refused execution: pilot daemon exec returned", file=sys.stderr)
        return 1
    claim_token: str | None = None
    if claim_authority is not None and claim_authority.mint:
        # Profile and receipt checks, then mint, then child (§5). Both happen
        # inside the operator prefix's own launcher: verify() authenticates the
        # runtime it was loaded from, so this process cannot verify a second,
        # disjoint prefix. A coordination, service or worker receipt there
        # fails closed before any JWT is signed.
        try:
            claim_values = _mint_claim_authority(claim_authority, repo=args.repo)
        except (OSError, UnicodeError, VerificationError) as exc:
            print(
                "verified toolchain refused execution: claim-authority binding requires a "
                f"verified operator prefix: {exc}",
                file=sys.stderr,
            )
            return 1
        # _trusted_environment admits only an allowlist, so no caller-supplied
        # AGENTIC_CLAIM_AUTHORITY_* or AGENTIC_GITHUB_* value survives; assert it.
        for key in list(environment):
            if key.startswith(("AGENTIC_CLAIM_AUTHORITY_", "AGENTIC_GITHUB_")):
                del environment[key]
        environment.update(claim_values)
        claim_token = claim_values["AGENTIC_CLAIM_AUTHORITY_TOKEN"]
    try:
        try:
            completed = _run_bounded(
                [
                    os.fspath(trusted_python),
                    "-I",
                    "-S",
                    "-B",
                    "-X",
                    f"pycache_prefix={_DISABLED_PYCACHE_PREFIX}",
                    "-c",
                    bootstrap_code,
                    os.fspath(site_root),
                    module,
                    *forwarded,
                ],
                cwd=args.repo,
                environment=environment,
                max_bytes=_MAX_COMMAND_OUTPUT_BYTES,
                # One workflow includes a 120s reader, separate cleanup,
                # bounded writer requests and local-context rechecks.
                timeout=600 if args.tool == "agentic-review-workflow" else 120,
            )
        except VerificationError as exc:
            print(f"verified toolchain refused execution: {exc}", file=sys.stderr)
            return 1
    finally:
        if claim_token is not None and claim_authority is not None:
            # Revocation on success, failure and timeout; expiry covers a crash.
            if not _revoke_claim_authority(claim_authority, claim_token, repo=args.repo):
                print(
                    "verified toolchain: claim-authority token revocation failed; "
                    "the token expires on its own",
                    file=sys.stderr,
                )
            claim_token = None
    sys.stdout.buffer.write(completed.stdout)
    sys.stderr.buffer.write(completed.stderr)
    if completed.returncode == 0 and bootstrap:
        try:
            if _repository_lock(args.repo) != expected_repository_lock:
                raise VerificationError("bootstrap did not install the reviewed repository lock")
        except (OSError, VerificationError) as exc:
            print(f"verified toolchain refused execution: {exc}", file=sys.stderr)
            return 1
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
