"""Register one exact host repository binding with the coordination service."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any

from agentic_task.active_binding_contract import (
    ACTIVE_BINDING_BASE_FIELDS,
    ACTIVE_BINDING_RECEIPT_FIELDS,
    ACTIVE_BINDING_SCHEMA_VERSION,
    active_binding_sha256,
)
from agentic_task.governance_client import (
    ActivatedRemote,
    GovernanceClientError,
    activate_remote,
    full_sha,
)
from agentic_task.governance_policy import normalize_remote, policy_content_hash
from agentic_task.verified_context import (
    VerifiedContextError,
    open_verified_active_binding_output_root,
    reject_fd_access_controls,
    require_verified_repo,
)


ALLOWED_READ_TOOLS = frozenset({"Read", "Glob", "Grep", "view_image", "update_plan"})
MAX_BINDING_BYTES = 65_536


class BindingError(RuntimeError):
    """Safe failure that never contains bearer or service-signing material."""


def _canonical_file(path: Path, *, label: str, executable: bool = False) -> Path:
    if not path.is_absolute() or path != Path(os.path.normpath(os.fspath(path))):
        raise BindingError(f"{label} must be an absolute canonical path")
    try:
        before = path.lstat()
        resolved = path.resolve(strict=True)
        after = resolved.stat()
    except OSError as exc:
        raise BindingError(f"{label} is unavailable") from exc
    if (
        path != resolved
        or stat.S_ISLNK(before.st_mode)
        or not stat.S_ISREG(after.st_mode)
        or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
        or after.st_nlink != 1
        or after.st_mode & 0o022
        or (executable and not after.st_mode & stat.S_IXUSR)
    ):
        raise BindingError(f"{label} is not an immutable regular file")
    return resolved


def _file_sha256(path: Path, *, label: str) -> str:
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        raise BindingError(f"{label} became unavailable") from exc


def _binding_from_activation(
    *,
    repository: Path,
    active: ActivatedRemote,
    prewrite_file: Path,
    git_executable: Path,
    git_sha256: str,
    allowed_read_tools: Sequence[str],
) -> dict[str, Any]:
    registration = active.registration
    if not isinstance(registration, Mapping):
        raise BindingError("service registration evidence is unavailable")
    policy = active.policy
    repository_policy = policy.get("repository")
    if not isinstance(repository_policy, Mapping):
        raise BindingError("protected policy repository binding is malformed")
    policy_commit = full_sha(repository, active.target_branch)
    expected_registration = {
        "project_id": str(policy.get("project_id", "")),
        "canonical_remote": normalize_remote(
            str(repository_policy.get("canonical_remote", ""))
        ),
        "git_host_repository_id": str(
            repository_policy.get("git_host_repository_id", "")
        ),
        "service_identity": str(policy.get("service_identity", "")),
        "target_branch": active.target_branch,
        "policy_version": str(policy.get("policy_version", "")),
        "policy_commit": policy_commit,
        "policy_hash": policy_content_hash(policy),
        "active": True,
    }
    if any(registration.get(field) != value for field, value in expected_registration.items()):
        raise BindingError("service registration differs from the protected policy")
    organization_id = registration.get("organization_id")
    if not isinstance(organization_id, str) or not organization_id:
        raise BindingError("service organization binding is unavailable")
    binding = {
        "schema_version": ACTIVE_BINDING_SCHEMA_VERSION,
        "repository_root": os.fspath(repository),
        "organization_id": organization_id,
        "project_id": expected_registration["project_id"],
        "canonical_remote": expected_registration["canonical_remote"],
        "git_host_repository_id": expected_registration["git_host_repository_id"],
        "service_identity": expected_registration["service_identity"],
        "target_branch": active.target_branch,
        "policy_version": expected_registration["policy_version"],
        "policy_commit": policy_commit,
        "policy_hash": expected_registration["policy_hash"],
        "adapter_sha256": _file_sha256(prewrite_file, label="installed prewrite module"),
        "git_executable": os.fspath(git_executable),
        "git_sha256": git_sha256,
        "allowed_read_tools": list(allowed_read_tools),
    }
    if set(binding) != ACTIVE_BINDING_BASE_FIELDS:
        raise BindingError("active binding implementation schema drifted")
    return binding


Activator = Callable[[Path, str | None], ActivatedRemote]


def create_active_binding(
    *,
    repository: Path,
    target_branch: str,
    request_id: str,
    prewrite_file: Path,
    git_executable: Path,
    git_sha256: str,
    allowed_read_tools: Sequence[str],
    activator: Activator = activate_remote,
) -> dict[str, Any]:
    """Register and return a service-signed, exact host binding receipt."""

    if not request_id or request_id != request_id.strip() or len(request_id) > 256:
        raise BindingError("active binding request ID is malformed")
    try:
        repository = require_verified_repo(repository)
    except (OSError, VerifiedContextError) as exc:
        raise BindingError("verified repository binding is unavailable") from exc
    prewrite_file = _canonical_file(prewrite_file, label="installed prewrite module")
    git_executable = _canonical_file(
        git_executable,
        label="verified Git executable",
        executable=True,
    )
    if (
        len(git_sha256) != 64
        or any(character not in "0123456789abcdef" for character in git_sha256)
        or _file_sha256(git_executable, label="verified Git executable") != git_sha256
    ):
        raise BindingError("verified Git executable differs from its reviewed digest")
    if (
        not allowed_read_tools
        or len(set(allowed_read_tools)) != len(allowed_read_tools)
        or any(tool not in ALLOWED_READ_TOOLS for tool in allowed_read_tools)
    ):
        raise BindingError("allowed read tools are duplicated or unsupported")

    active = activator(repository, target_branch)
    binding = _binding_from_activation(
        repository=repository,
        active=active,
        prewrite_file=prewrite_file,
        git_executable=git_executable,
        git_sha256=git_sha256,
        allowed_read_tools=allowed_read_tools,
    )
    digest = active_binding_sha256(binding)
    try:
        require_verified_repo(repository)
    except (OSError, VerifiedContextError) as exc:
        raise BindingError("verified repository changed before service registration") from exc
    result = active.backend.register_active_binding(
        {
            "binding": binding,
            "request_id": request_id,
            "idempotency_key": request_id,
        }
    )
    if not isinstance(result, Mapping) or result.get("ok") is not True:
        code = "registration_rejected"
        if isinstance(result, Mapping) and isinstance(result.get("error"), Mapping):
            candidate = result["error"].get("code")
            if isinstance(candidate, str) and candidate:
                code = candidate
        raise BindingError(f"service rejected active binding registration ({code})")
    receipt = {
        **binding,
        **{
            field: result.get(field)
            for field in ACTIVE_BINDING_RECEIPT_FIELDS - ACTIVE_BINDING_BASE_FIELDS
        },
    }
    if (
        set(receipt) != ACTIVE_BINDING_RECEIPT_FIELDS
        or receipt.get("active_binding_sha256") != digest
        or receipt.get("active_binding_status") != "active"
        or any(receipt.get(field) is None for field in ACTIVE_BINDING_RECEIPT_FIELDS)
    ):
        raise BindingError("service returned a malformed active binding receipt")
    encoded = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_BINDING_BYTES:
        raise BindingError("service active binding receipt exceeds the host limit")
    try:
        require_verified_repo(repository)
    except (OSError, VerifiedContextError) as exc:
        raise BindingError("verified repository changed after service registration") from exc
    return receipt


def _write_new_private_json(path: Path, value: Mapping[str, Any], *, repository: Path) -> None:
    if (
        not path.is_absolute()
        or path != Path(os.path.normpath(os.fspath(path)))
        or path.name in {"", ".", ".."}
    ):
        raise BindingError("active binding output path must be absolute and canonical")
    try:
        path.relative_to(repository)
    except ValueError:
        pass
    else:
        raise BindingError("active binding output must remain outside the repository")
    root_fd = -1
    descriptor = -1
    temporary = f".{path.name}.{os.getpid()}.tmp"
    try:
        output_root, root_fd = open_verified_active_binding_output_root()
        if path.parent != output_root:
            raise BindingError(
                "active binding output differs from the launcher-bound output root"
            )
        marker = os.fstat(root_fd)
        reject_fd_access_controls(root_fd, "active binding output directory")
        if marker.st_uid != os.geteuid() or stat.S_IMODE(marker.st_mode) != 0o700:
            raise BindingError(
                "active binding output directory must be current-user-owned mode 0700"
            )
        try:
            os.stat(path.name, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise BindingError("active binding output already exists")
        encoded = json.dumps(value, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        descriptor = os.open(
            temporary,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=root_fd,
        )
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(
            temporary,
            path.name,
            src_dir_fd=root_fd,
            dst_dir_fd=root_fd,
            follow_symlinks=False,
        )
        os.unlink(temporary, dir_fd=root_fd)
        os.fsync(root_fd)
        rebound_root, rebound_fd = open_verified_active_binding_output_root()
        try:
            if rebound_root != output_root or (
                os.fstat(rebound_fd).st_dev,
                os.fstat(rebound_fd).st_ino,
            ) != (marker.st_dev, marker.st_ino):
                raise BindingError("active binding output root changed during publication")
        finally:
            os.close(rebound_fd)
    except BindingError:
        raise
    except (OSError, VerifiedContextError) as exc:
        raise BindingError("active binding output could not be created safely") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if root_fd >= 0:
            try:
                os.unlink(temporary, dir_fd=root_fd)
            except FileNotFoundError:
                pass
            os.close(root_fd)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-branch", required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--allowed-read-tool", action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        repository = require_verified_repo(Path(os.environ["AGENTIC_VERIFIED_REPO"]))
        prewrite_file = Path(__file__).with_name("prewrite.py")
        git = Path(os.environ["AGENTIC_GIT_EXECUTABLE"])
        binding = create_active_binding(
            repository=repository,
            target_branch=arguments.target_branch,
            request_id=arguments.request_id,
            prewrite_file=prewrite_file,
            git_executable=git,
            git_sha256=_file_sha256(git, label="verified Git executable"),
            allowed_read_tools=arguments.allowed_read_tool,
        )
        require_verified_repo(repository)
        _write_new_private_json(arguments.output, binding, repository=repository)
    except (BindingError, GovernanceClientError, KeyError, OSError, VerifiedContextError) as exc:
        print(f"active binding registration failed: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - final secret-safe process boundary
        print(f"active binding registration failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"wrote one service-signed active repository binding to {arguments.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["ALLOWED_READ_TOOLS", "BindingError", "create_active_binding", "main"]
