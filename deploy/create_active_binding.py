#!/usr/bin/env python3
"""Create one exact external active-repository latch for the proposer hook."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
for import_root in (ROOT / "src", ROOT / "scripts"):
    if str(import_root) not in sys.path:
        sys.path.insert(0, str(import_root))

from agentic_task.postgres import PostgresStore  # noqa: E402
import provision_pilot_identity as provisioner  # noqa: E402
import run_pilot_service as pilot  # noqa: E402


ALLOWED_READ_TOOLS = frozenset({"Read", "Glob", "Grep", "view_image", "update_plan"})
MAX_FILE_BYTES = 1_048_576


class BindingError(RuntimeError):
    """Safe failure that never contains credential or policy-key material."""


def _canonical_path(path: Path, *, label: str, directory: bool = False) -> Path:
    if not path.is_absolute():
        raise BindingError(f"{label} must be an absolute path")
    try:
        before = path.lstat()
        resolved = path.resolve(strict=True)
        after = resolved.stat()
    except OSError as exc:
        raise BindingError(f"{label} is unavailable") from exc
    expected_kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        path != resolved
        or stat.S_ISLNK(before.st_mode)
        or not expected_kind(after.st_mode)
        or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
    ):
        raise BindingError(f"{label} must be canonical and may not be a symlink")
    return resolved


def _trusted_file(path: Path, *, label: str, executable: bool = False) -> Path:
    resolved = _canonical_path(path, label=label)
    metadata = resolved.stat()
    owner_is_trusted = metadata.st_uid == 0 or (
        metadata.st_uid == os.geteuid() and metadata.st_mode & 0o222 == 0
    )
    if (
        not owner_is_trusted
        or metadata.st_mode & 0o022
        or metadata.st_nlink != 1
        or (executable and not metadata.st_mode & stat.S_IXUSR)
    ):
        raise BindingError(f"{label} is not an immutable operator-controlled file")
    return resolved


def _managed_data_file(path: Path, *, label: str) -> Path:
    resolved = _canonical_path(path, label=label)
    metadata = resolved.stat()
    if metadata.st_mode & 0o022 or metadata.st_size > MAX_FILE_BYTES:
        raise BindingError(f"{label} is writable by an untrusted account or too large")
    return resolved


def _git(
    git: Path,
    repository: Path,
    *arguments: str,
) -> str:
    result = subprocess.run(
        [str(git), "-C", str(repository), *arguments],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env={
            "HOME": "/nonexistent",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PATH": "/nonexistent",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
    )
    if result.returncode != 0:
        raise BindingError("local repository binding could not be resolved")
    return result.stdout.strip()


def _verify_repository(
    repository: Path,
    *,
    git: Path,
    canonical_remote: str,
    target_branch: str,
    policy_commit: str,
    policy: Mapping[str, Any],
) -> None:
    root = _git(git, repository, "rev-parse", "--show-toplevel")
    commit = _git(
        git,
        repository,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{target_branch}^{{commit}}",
    ).lower()
    remote = _git(git, repository, "remote", "get-url", "origin")
    try:
        local_policy = json.loads(
            _git(
                git,
                repository,
                "show",
                f"{policy_commit}:.agents/agent-governance.json",
            )
        )
    except json.JSONDecodeError as exc:
        raise BindingError("local protected policy is invalid JSON") from exc
    if (
        Path(root).resolve() != repository
        or commit != policy_commit
        or remote != canonical_remote
        or local_policy != policy
    ):
        raise BindingError("local clone differs from the signed protected-policy binding")


def _pinned_install_root(prewrite_file: Path, executable: Path) -> Path:
    candidates = [
        ancestor
        for ancestor in prewrite_file.parents
        if ancestor.name.startswith("sha256-") and len(ancestor.name) == 71
    ]
    if len(candidates) != 1:
        raise BindingError("installed prewrite adapter lacks one content-addressed root")
    install_root = candidates[0]
    try:
        prewrite_relative = prewrite_file.relative_to(install_root)
        executable.relative_to(install_root)
    except ValueError as exc:
        raise BindingError("hook artifacts are outside the pinned adapter install") from exc
    if prewrite_relative.parts[-2:] != ("agentic_task", "prewrite.py"):
        raise BindingError("installed prewrite.py is outside the agentic_task package")
    marker = _trusted_file(install_root / "WHEEL.SHA256", label="wheel hash marker")
    expected = install_root.name.removeprefix("sha256-")
    try:
        observed = marker.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise BindingError("wheel hash marker is unreadable") from exc
    if observed != expected or any(character not in "0123456789abcdef" for character in expected):
        raise BindingError("wheel hash marker differs from the pinned install root")
    return install_root


def _database_epoch(store: PostgresStore) -> int:
    with store.transaction() as cursor:
        cursor.execute("SELECT extract(epoch FROM clock_timestamp())::bigint")
        row = cursor.fetchone()
    if row is None or isinstance(row[0], bool) or not isinstance(row[0], int) or row[0] < 0:
        raise BindingError("PostgreSQL policy-evidence clock is unavailable")
    return int(row[0])


def _write_new_private_json(path: Path, value: Mapping[str, Any], *, repository: Path) -> None:
    if not path.is_absolute() or path.resolve(strict=False) != path:
        raise BindingError("active binding output path must be absolute and canonical")
    try:
        path.relative_to(repository)
    except ValueError:
        pass
    else:
        raise BindingError("active binding output must remain outside the repository")
    parent = _canonical_path(path.parent, label="active binding output directory", directory=True)
    metadata = parent.stat()
    if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
        raise BindingError("active binding output directory must be current-user-owned and private")
    encoded = json.dumps(value, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    temporary = parent / f".{path.name}.{os.getpid()}.tmp"
    descriptor = -1
    try:
        if path.exists() or path.is_symlink():
            raise BindingError("active binding output already exists")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path, follow_symlinks=False)
        directory_descriptor = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except FileExistsError as exc:
        raise BindingError("active binding output already exists") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def create_active_binding(
    *,
    store: PostgresStore,
    repository: Path,
    catalog_path: Path,
    bundle_path: Path,
    policy_evidence_key: bytes,
    integration_app_id: int,
    prewrite_file: Path,
    agentic_task_executable: Path,
    git_executable: Path,
    allowed_read_tools: Sequence[str],
) -> dict[str, Any]:
    """Reconcile every authoritative source and return the exact latch object."""

    if len(policy_evidence_key) < 32:
        raise BindingError("policy evidence key contains invalid material")
    if (
        isinstance(integration_app_id, bool)
        or not isinstance(integration_app_id, int)
        or integration_app_id <= 0
    ):
        raise BindingError("integration GitHub App ID must be positive")
    repository = _canonical_path(repository, label="repository root", directory=True)
    repository_status = repository.stat()
    if repository_status.st_uid != os.geteuid() or repository_status.st_mode & 0o022:
        raise BindingError("repository root is not current-user controlled")
    catalog_path = _managed_data_file(catalog_path, label="worker catalog")
    bundle_path = _managed_data_file(bundle_path, label="protected policy bundle")
    prewrite_file = _trusted_file(prewrite_file, label="installed prewrite.py")
    agentic_task_executable = _trusted_file(
        agentic_task_executable,
        label="installed agentic-task",
        executable=True,
    )
    _pinned_install_root(prewrite_file, agentic_task_executable)
    git_executable = _trusted_file(
        git_executable,
        label="offline repository-verification git executable",
        executable=True,
    )
    if (
        len(set(allowed_read_tools)) != len(allowed_read_tools)
        or any(tool not in ALLOWED_READ_TOOLS for tool in allowed_read_tools)
    ):
        raise BindingError("allowed read tools are duplicated or unsupported")

    pilot.require_runtime_database_privileges(store)
    registration = store.registered_repository(pilot.EXPECTED_PROJECT_ID)
    if registration is None:
        raise BindingError("pilot registration is unavailable")
    evidence_epoch = _database_epoch(store)
    try:
        pilot._require_database_registration_scope(registration)
        evidence, policy = pilot.derive_policy_evidence(
            bundle_path,
            registration,
            policy_evidence_key,
            clock=lambda: evidence_epoch,
            expected_integration_app_id=integration_app_id,
        )
    except Exception as exc:
        raise BindingError("fresh signed active policy evidence is unavailable") from exc
    if evidence.get("active") is not True or not isinstance(policy, Mapping):
        raise BindingError("pilot registration and policy are not active")
    catalog = pilot.load_worker_catalog(
        catalog_path,
        canonical_remote=str(evidence["canonical_remote"]),
    )
    pilot.require_provisioned_catalog(store, catalog)
    _verify_repository(
        repository,
        git=git_executable,
        canonical_remote=str(evidence["canonical_remote"]),
        target_branch=str(evidence["target_branch"]),
        policy_commit=str(evidence["policy_commit"]),
        policy=policy,
    )
    if store.registered_repository(pilot.EXPECTED_PROJECT_ID) != registration:
        raise BindingError("pilot registration changed while the latch was constructed")

    try:
        adapter_sha256 = hashlib.sha256(prewrite_file.read_bytes()).hexdigest()
    except OSError as exc:
        raise BindingError("installed prewrite.py became unavailable") from exc
    _verify_repository(
        repository,
        git=git_executable,
        canonical_remote=str(evidence["canonical_remote"]),
        target_branch=str(evidence["target_branch"]),
        policy_commit=str(evidence["policy_commit"]),
        policy=policy,
    )

    return {
        "schema_version": "1.0",
        "repository_root": str(repository),
        "project_id": str(evidence["project_id"]),
        "canonical_remote": str(evidence["canonical_remote"]),
        "git_host_repository_id": str(evidence["git_host_repository_id"]),
        "target_branch": str(evidence["target_branch"]),
        "policy_version": str(evidence["policy_version"]),
        "policy_commit": str(evidence["policy_commit"]),
        "policy_hash": str(evidence["policy_hash"]),
        "adapter_sha256": adapter_sha256,
        "agentic_task_executable": str(agentic_task_executable),
        # Generic shell commands are deliberately absent from the active profile.
        "read_only_executables": {},
        "allowed_read_tools": list(allowed_read_tools),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-root", type=Path, required=True)
    parser.add_argument("--worker-catalog-file", type=Path, required=True)
    parser.add_argument("--policy-bundle", type=Path, required=True)
    parser.add_argument("--policy-evidence-key-file", type=Path, required=True)
    parser.add_argument("--integration-app-id", type=int, required=True)
    parser.add_argument("--installed-prewrite-file", type=Path, required=True)
    parser.add_argument("--agentic-task-executable", type=Path, required=True)
    parser.add_argument("--git-executable", type=Path, required=True)
    parser.add_argument("--allowed-read-tool", action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--db-password-file", type=Path, required=True)
    parser.add_argument("--db-host", default="127.0.0.1")
    parser.add_argument("--db-port", type=int, default=5432)
    parser.add_argument("--db-user", default="agentic_runtime")
    parser.add_argument("--db-name", default="agentic_governance")
    parser.add_argument("--db-sslmode", default="require")
    arguments = parser.parse_args(argv)
    try:
        policy_key = provisioner._private_bytes(
            arguments.policy_evidence_key_file,
            "policy evidence key",
        )
        store = PostgresStore(
            provisioner.database_dsn(
                arguments.db_password_file,
                host=arguments.db_host,
                port=arguments.db_port,
                user=arguments.db_user,
                database=arguments.db_name,
                sslmode=arguments.db_sslmode,
            )
        )
        binding = create_active_binding(
            store=store,
            repository=arguments.repository_root,
            catalog_path=arguments.worker_catalog_file,
            bundle_path=arguments.policy_bundle,
            policy_evidence_key=policy_key,
            integration_app_id=arguments.integration_app_id,
            prewrite_file=arguments.installed_prewrite_file,
            agentic_task_executable=arguments.agentic_task_executable,
            git_executable=arguments.git_executable,
            allowed_read_tools=arguments.allowed_read_tool,
        )
        _write_new_private_json(
            arguments.output,
            binding,
            repository=arguments.repository_root.resolve(strict=True),
        )
    except (BindingError, provisioner.ProvisioningError) as exc:
        print(f"active binding creation failed: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"active binding creation failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"wrote one active repository binding to {arguments.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
