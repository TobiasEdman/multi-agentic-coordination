"""Transactional installer for cross-runtime coordination artifacts."""

from __future__ import annotations

import difflib
import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import secrets
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from agentic_task.governance_git import run_bounded_process
from agentic_task.verified_context import (
    VerifiedContextError,
    _InstallerTransaction,
    _InitRecovery,
    _activate_init_recovery,
    _arm_init_recovery,
    _check_init_recovery,
    _forget_init_plan,
    _register_init_plan,
    _require_verified_repo_for_recovery,
    _revoke_init_recovery,
    _begin_installer_transaction,
    _check_installer_transaction,
    _finish_installer_transaction,
    _register_uninit_plan,
    _reject_fd_access_controls,
    require_verified_repo,
)

INSTALLER_VERSION = "4"
SUPPORTED_INSTALLER_VERSIONS = {"1", "2", "3", INSTALLER_VERSION}
MANIFEST_PATH = Path(".agents/install-manifest.json")
PROFILES = {"coordination", "review"}
_TOOLCHAIN_LOCK_PATH = Path(".agents/toolchain-lock.json")
_INSTALLER_V4_PLACEHOLDER_LOCK = "toolchain-lock-installer-v4.json"
BLOCK_START = "<!-- agentic-task:coordination:start -->"
BLOCK_END = "<!-- agentic-task:coordination:end -->"
_OS_MANAGED_XATTRS = frozenset({"com.apple.provenance"})
MAX_MANAGED_ARTIFACT_BYTES = 2 * 1024 * 1024
MAX_MANAGED_PLAN_BYTES = 32 * 1024 * 1024
MAX_INSTALLER_GIT_OUTPUT_BYTES = 8 * 1024 * 1024


def _git_executable() -> str:
    """Use the absolute Git bound by the trusted operator runtime when set."""
    return os.environ.get("AGENTIC_GIT_EXECUTABLE", "git")


def _installer_git_environment(git: str) -> dict[str, str]:
    git_parent = str(Path(git).parent) if Path(git).is_absolute() else "/usr/bin"
    return {
        "PATH": f"{git_parent}:/usr/bin:/bin",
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


def _run_installer_git(
    repo: Path,
    *arguments: str,
    text: bool = False,
    maximum: int = 8 * 1_048_576,
) -> subprocess.CompletedProcess[Any]:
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
        str(repo),
        *arguments,
    ]
    try:
        raw = run_bounded_process(
            command,
            timeout=30,
            environment=_installer_git_environment(git),
            maximum=maximum,
        )
    except (OSError, RuntimeError) as exc:
        raise InstallerError("bounded installer Git query failed") from exc
    if not text:
        return raw
    return subprocess.CompletedProcess(
        raw.args,
        raw.returncode,
        stdout=raw.stdout.decode("utf-8", errors="replace"),
        stderr=raw.stderr.decode("utf-8", errors="replace"),
    )

_COORDINATION_RESOURCES = {
    Path(".agents/README.md"): "agents-readme.md",
    Path(".agents/schema.json"): "schema.json",
    Path(".agents/tasks/.gitkeep"): "tasks.gitkeep",
    Path(".agents/handoff-schema.json"): "handoff-schema.json",
    Path(".agents/handoffs/.gitkeep"): "handoffs.gitkeep",
    _TOOLCHAIN_LOCK_PATH: "toolchain-lock.json",
}
_REVIEW_RESOURCES = {
    Path(".agents/prompts/pragmatic-reviewer.md"): "pragmatic-reviewer.md",
    Path(".agents/prompts/security-reviewer.md"): "security-reviewer.md",
    Path(".agents/prompts/docs-reviewer.md"): "docs-reviewer.md",
    Path(".agents/prompts/reviewer-system-contract.md"): "reviewer-system-contract.md",
    Path(".agents/review-resource-check.py"): "review-resource-check.py",
    Path(".agents/review-resources.json"): "review-resources.json",
    Path(".github/workflows/agent-review.yml"): "agent-review.yml",
}
_INSTRUCTION_RESOURCES = {
    Path("AGENTS.md"): "agents-block.md",
    Path("CLAUDE.md"): "claude-block.md",
}
_V1_RESOURCE_OVERRIDES = {
    Path("AGENTS.md"): "agents-block-installer-v1.md",
    Path("CLAUDE.md"): "claude-block-installer-v1.md",
    Path(".agents/README.md"): "agents-readme-installer-v1.md",
    Path(".agents/schema.json"): "schema-installer-v1.json",
    Path(".agents/prompts/pragmatic-reviewer.md"): (
        "pragmatic-reviewer-installer-v3.md"
    ),
    Path(".agents/prompts/security-reviewer.md"): (
        "security-reviewer-installer-v3.md"
    ),
    Path(".agents/prompts/docs-reviewer.md"): "docs-reviewer-installer-v3.md",
    Path(".github/workflows/agent-review.yml"): "agent-review-installer-v3.yml",
}
_V2_RESOURCE_OVERRIDES = {
    Path("AGENTS.md"): "agents-block-installer-v2.md",
    Path("CLAUDE.md"): "claude-block-installer-v2.md",
    Path(".agents/README.md"): "agents-readme-installer-v2.md",
    Path(".agents/schema.json"): "schema-installer-v3.json",
    Path(".agents/prompts/pragmatic-reviewer.md"): (
        "pragmatic-reviewer-installer-v3.md"
    ),
    Path(".agents/prompts/security-reviewer.md"): (
        "security-reviewer-installer-v3.md"
    ),
    Path(".agents/prompts/docs-reviewer.md"): "docs-reviewer-installer-v3.md",
    Path(".github/workflows/agent-review.yml"): "agent-review-installer-v3.yml",
}
_V3_RESOURCE_OVERRIDES = {
    Path("AGENTS.md"): "agents-block-installer-v3.md",
    Path("CLAUDE.md"): "claude-block-installer-v3.md",
    Path(".agents/README.md"): "agents-readme-installer-v3.md",
    Path(".agents/schema.json"): "schema-installer-v3.json",
    Path(".agents/handoff-schema.json"): "handoff-schema-installer-v3.json",
    Path(".agents/prompts/pragmatic-reviewer.md"): "pragmatic-reviewer-installer-v3.md",
    Path(".agents/prompts/security-reviewer.md"): "security-reviewer-installer-v3.md",
    Path(".agents/prompts/docs-reviewer.md"): "docs-reviewer-installer-v3.md",
    Path(".github/workflows/agent-review.yml"): "agent-review-installer-v3.yml",
}
_POST_V2_RESOURCES = {
    Path(".agents/handoff-schema.json"),
    Path(".agents/handoffs/.gitkeep"),
}
_V4_ONLY_RESOURCES = {
    Path(".agents/toolchain-lock.json"),
    Path(".agents/prompts/reviewer-system-contract.md"),
    Path(".agents/review-resource-check.py"),
    Path(".agents/review-resources.json"),
}
_LEGACY_RESOURCE_MIGRATIONS = {
    Path(".agents/README.md"): (
        "agents-readme-legacy-v1.md",
        "agents-readme-legacy-v2.md",
        "agents-readme-legacy-v3.md",
        "agents-readme-installer-v1.md",
        "agents-readme-installer-v2.md",
        "agents-readme-installer-v3.md",
        "agents-readme-installer-v4-initial.md",
        "agents-readme-installer-v4.md",
    ),
    Path(".agents/schema.json"): (
        "schema-installer-v1.json",
        "schema-installer-v3.json",
        "schema-installer-v4.json",
    ),
    Path(".agents/handoff-schema.json"): (
        "handoff-schema-installer-v3.json",
        "handoff-schema-installer-v4.json",
    ),
    Path(".agents/prompts/pragmatic-reviewer.md"): (
        "pragmatic-reviewer-installer-v3.md", "pragmatic-reviewer-installer-v4.md",
    ),
    Path(".agents/prompts/security-reviewer.md"): (
        "security-reviewer-installer-v3.md", "security-reviewer-installer-v4.md",
    ),
    Path(".agents/prompts/docs-reviewer.md"): (
        "docs-reviewer-installer-v3.md", "docs-reviewer-installer-v4.md",
    ),
    Path(".github/workflows/agent-review.yml"): (
        "agent-review-installer-v3.yml", "agent-review-installer-v4.yml",
    ),
    Path(".agents/review-resource-check.py"): ("review-resource-check-installer-v4.py",),
    Path(".agents/review-resources.json"): ("review-resources-installer-v4.json",),
    _TOOLCHAIN_LOCK_PATH: (_INSTALLER_V4_PLACEHOLDER_LOCK,),
}
# Blocks earlier installer-v4 releases rendered. Receipt recovery accepts them
# so an install made before a block changed can be recovered, then refreshed.
_LEGACY_BLOCK_RENDERINGS = {
    Path("CLAUDE.md"): ("claude-block-installer-v4.md",),
}
_COORDINATION_PATHS = {path.as_posix() for path in _INSTRUCTION_RESOURCES | _COORDINATION_RESOURCES}
_REVIEW_PATHS = {path.as_posix() for path in _REVIEW_RESOURCES}
_COORDINATION_DIRECTORIES = {".agents", ".agents/tasks", ".agents/handoffs"}
_REVIEW_DIRECTORIES = {
    ".agents",
    ".agents/tasks",
    ".agents/handoffs",
    ".agents/prompts",
    ".github",
    ".github/workflows",
}


class InstallerError(RuntimeError):
    """A safe, user-facing installer failure."""


class _MutationAppliedError(InstallerError):
    """A write failed after its atomic filesystem mutation completed."""

    def __init__(self, message: str, marker: _FilesystemMarker | None = None) -> None:
        super().__init__(message)
        self.marker = marker


@dataclass(frozen=True)
class FileMetadata:
    mode: int
    uid: int
    gid: int
    atime_ns: int | None = field(compare=False)
    mtime_ns: int | None
    xattrs: tuple[tuple[str, bytes], ...]


@dataclass(frozen=True)
class _FilesystemMarker:
    device: int
    inode: int
    mode: int
    uid: int
    gid: int
    links: int
    size: int
    modified_ns: int
    changed_ns: int


@dataclass
class _BoundRoot:
    path: Path
    descriptor: int
    marker: _FilesystemMarker
    directories: dict[Path, _FilesystemMarker]


@dataclass(frozen=True)
class _AppliedChange:
    change: Change
    marker: _FilesystemMarker | None
    outcome: str = "applied"


@dataclass(frozen=True)
class _AppliedDirectory:
    directory: DirectoryRef
    marker: _FilesystemMarker | None
    metadata: FileMetadata | None = None
    outcome: str = "applied"


@dataclass(frozen=True)
class Change:
    path: Path
    before: bytes | None
    after: bytes | None
    action: str
    scope: str = "repo"
    before_metadata: FileMetadata | None = None
    after_metadata: FileMetadata | None = None


@dataclass(frozen=True)
class _ReceiptRecovery:
    """Receipt trust rebuilt from packaged bytes; see _plan_receipt_recovery."""

    superseded_relative: Path | None
    preconditions: tuple[FilePrecondition, ...]


@dataclass(frozen=True)
class DirectoryRef:
    path: Path
    scope: str = "repo"


@dataclass(frozen=True)
class FilePrecondition:
    path: Path
    expected: bytes
    metadata: FileMetadata
    scope: str = "repo"


@dataclass(frozen=True)
class RepositoryPathPrecondition:
    path: Path
    kind: str
    content: bytes | None
    metadata: FileMetadata | None
    marker: _FilesystemMarker | None


@dataclass(frozen=True)
class RepositoryPrecondition:
    repo: Path
    head: str
    status: bytes
    git_dir: Path
    trusted_root: Path
    paths: tuple[RepositoryPathPrecondition, ...]


@dataclass(frozen=True)
class InstallPlan:
    command: str
    repo: Path
    trusted_root: Path
    profile: str | None
    status: str
    changes: tuple[Change, ...]
    actions: tuple[dict[str, Any], ...]
    create_directories: tuple[DirectoryRef, ...] = ()
    remove_directories: tuple[DirectoryRef, ...] = ()
    preconditions: tuple[FilePrecondition, ...] = ()
    repository_preconditions: tuple[RepositoryPrecondition, ...] = ()

    def result(self, *, applied: bool) -> dict[str, Any]:
        return {
            "schema_version": "1",
            "command": self.command,
            "mode": "apply" if applied else "dry-run",
            "status": "applied" if applied and self.changes else self.status,
            "profile": self.profile,
            "repository": str(self.repo),
            "actions": list(self.actions),
        }


def plan_init(repo: Path, profile: str = "coordination") -> InstallPlan:
    plan = _plan_init(repo, profile)
    _register_init_plan(plan)
    return plan


def _plan_init(repo: Path, profile: str) -> InstallPlan:
    repo = _repository_root(repo)
    trusted_root = _git_common_dir(repo)
    if profile not in PROFILES:
        raise InstallerError(f"unknown profile: {profile}")

    manifest_file = repo / MANIFEST_PATH
    receipt_relative = _receipt_path(repo)
    if _path_exists(manifest_file):
        manifest_bytes, _ = _read_file(repo, MANIFEST_PATH)
        manifest = _load_manifest(
            manifest_bytes,
            manifest_file,
            permit_current_resource_drift=True,
        )
        allowed = _manifest_paths(manifest) | {MANIFEST_PATH.as_posix()}
        _require_clean_except(repo, allowed)
        repository_precondition = _repository_precondition(repo)
        installed_profile = manifest["profile"]
        if installed_profile != profile:
            raise InstallerError(
                "profile conflict: "
                f"installed={installed_profile}, requested={profile}; "
                "run uninit before changing profiles"
            )
        recovery: _ReceiptRecovery | None = None
        receipt_bytes: bytes | None
        receipt_metadata: FileMetadata | None
        try:
            receipt_bytes, receipt_metadata, trusted_created_directories = _require_trusted_receipt(
                repo, trusted_root, receipt_relative, manifest, manifest_bytes
            )
        except InstallerError as refusal:
            try:
                recovered = _plan_receipt_recovery(
                    repo, trusted_root, receipt_relative, manifest, manifest_bytes
                )
            except InstallerError as exc:
                raise InstallerError(f"{refusal}; receipt recovery refused: {exc}") from exc
            if recovered is None:
                raise
            recovery, receipt_bytes, receipt_metadata, trusted_created_directories = recovered
        _verify_manifest(repo, manifest)
        return _plan_upgrade(
            repo,
            trusted_root,
            receipt_relative,
            manifest,
            manifest_bytes,
            receipt_bytes,
            receipt_metadata,
            trusted_created_directories,
            repository_precondition,
            recovery=recovery,
        )

    if _path_exists(trusted_root / receipt_relative):
        raise InstallerError(
            "trusted installer receipt exists without a repository manifest; "
            "manual audit is required"
        )

    _require_clean_except(repo, set())
    repository_precondition = _repository_precondition(repo)
    changes: list[Change] = []
    actions: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    instruction_blocks = _instruction_blocks()

    for relative in _INSTRUCTION_RESOURCES:
        change, artifact = _plan_managed_block(repo, relative, instruction_blocks[relative])
        changes.append(change)
        artifacts.append(artifact)
        actions.append(_action(relative, [change], artifact))

    resource_files = _profile_resources(profile)
    for relative, content in resource_files.items():
        file_changes, artifact = _plan_file(repo, relative, content)
        changes.extend(file_changes)
        artifacts.append(artifact)
        actions.append(_action(relative, file_changes, artifact))

    preconditions = _unchanged_preconditions(repo, artifacts, changes)

    prospective_paths = [change.path for change in changes] + [MANIFEST_PATH]
    created_directories = _missing_parent_directories(repo, prospective_paths)
    manifest = {
        "schema_version": "1",
        "installer_version": INSTALLER_VERSION,
        "profile": profile,
        "created_directories": [path.as_posix() for path in created_directories],
        "artifacts": artifacts,
    }
    _validate_manifest(manifest, Path("<planned manifest>"))
    manifest_bytes = _canonical_json(manifest)
    manifest_change = _new_change(MANIFEST_PATH, None, manifest_bytes, "create")
    changes.append(manifest_change)
    actions.append(
        _action(
            MANIFEST_PATH,
            [manifest_change],
            {"owned": True, "kind": "manifest"},
        )
    )

    trusted_created_directories = _missing_parent_directories(
        trusted_root,
        [receipt_relative],
        enforce_repo_metadata=False,
    )
    receipt = _receipt_document(
        repo,
        manifest,
        manifest_bytes,
        trusted_created_directories,
    )
    receipt_bytes = _canonical_json(receipt)
    receipt_change = _new_change(
        receipt_relative,
        None,
        receipt_bytes,
        "create trusted receipt",
        scope="trusted",
        mode=0o600,
    )
    changes.append(receipt_change)

    repo_directories = tuple(DirectoryRef(path) for path in created_directories)
    trusted_directories = tuple(
        DirectoryRef(path, "trusted") for path in trusted_created_directories
    )
    directory_actions = [
        _operation_action(
            directory.path,
            "create directory",
            directory.scope,
            trusted_root,
        )
        for directory in repo_directories + trusted_directories
    ]
    receipt_action = _operation_action(
        receipt_relative,
        "create trusted receipt",
        "trusted",
        trusted_root,
        before=None,
        after=receipt_bytes,
    )
    return InstallPlan(
        "init",
        repo,
        trusted_root,
        profile,
        "planned",
        tuple(changes),
        tuple(directory_actions + actions + [receipt_action]),
        repo_directories + trusted_directories,
        preconditions=preconditions,
        repository_preconditions=(repository_precondition,),
    )


def _plan_upgrade(
    repo: Path,
    trusted_root: Path,
    receipt_relative: Path,
    old_manifest: Mapping[str, Any],
    old_manifest_bytes: bytes,
    old_receipt_bytes: bytes | None,
    old_receipt_metadata: FileMetadata | None,
    trusted_created_directories: tuple[Path, ...],
    repository_precondition: RepositoryPrecondition,
    *,
    recovery: _ReceiptRecovery | None = None,
) -> InstallPlan:
    """Upgrade or refresh a verified install.

    File and replace artifacts keep their rollback boundary. A block artifact
    re-records its hashes from the current bytes: everything before the block
    is the repository's own text, which rollback leaves in place.
    """
    old_version = str(old_manifest["installer_version"])
    if old_version not in {"1", "2", "3", INSTALLER_VERSION}:
        raise InstallerError("unsupported installer upgrade path")
    operation = "refresh" if old_version == INSTALLER_VERSION else "upgrade"

    profile = str(old_manifest["profile"])
    blocks = _instruction_blocks()
    resources = _profile_resources(profile)
    old_artifacts = {_artifact_path(item["path"]): item for item in old_manifest["artifacts"]}
    changes: list[Change] = []
    actions: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []

    for relative, block in blocks.items():
        old_artifact = old_artifacts.get(relative)
        if old_artifact is None:  # pragma: no cover - every supported version has both blocks
            change, artifact = _plan_managed_block(repo, relative, block)
            changes.append(change)
            actions.append(_action(relative, [change], artifact))
            artifacts.append(artifact)
            continue
        before, metadata = _read_file(repo, relative)
        if old_artifact["owned"]:
            after = _managed_fragment("", block).encode()
            artifact = {
                "path": relative.as_posix(),
                "kind": "file",
                "owned": True,
                "before_sha256": None,
                "after_sha256": _sha256(after),
            }
        else:
            old_fragment = old_artifact["fragment"].encode()
            original = before[: -len(old_fragment)]
            try:
                original_text = original.decode("utf-8")
            except UnicodeDecodeError as exc:  # pragma: no cover - prior manifest verified
                raise InstallerError(f"managed instruction file is not UTF-8: {relative}") from exc
            fragment = _managed_fragment(original_text, block)
            after = original + fragment.encode()
            artifact = {
                "path": relative.as_posix(),
                "kind": "block",
                "owned": False,
                "before_sha256": _sha256(original),
                "after_sha256": _sha256(after),
                "fragment": fragment,
            }
        path_changes: list[Change] = []
        if before != after:
            path_changes.append(
                Change(
                    relative,
                    before,
                    after,
                    operation,
                    before_metadata=metadata,
                    after_metadata=metadata,
                )
            )
            changes.extend(path_changes)
        actions.append(_action(relative, path_changes, artifact))
        artifacts.append(artifact)

    for relative, after in resources.items():
        old_artifact = old_artifacts.get(relative)
        if old_artifact is None:
            path_changes, artifact = _plan_file(repo, relative, after)
            changes.extend(path_changes)
            actions.append(_action(relative, path_changes, artifact))
            artifacts.append(artifact)
            continue
        before, metadata = _read_file(repo, relative)
        if relative == _TOOLCHAIN_LOCK_PATH:
            after = _retained_release_lock(before, after)
            resources[relative] = after
        artifact = dict(old_artifact)
        artifact["after_sha256"] = _sha256(after)
        if before != after and not old_artifact["owned"] and old_artifact["kind"] == "file":
            legacy_resource = _matching_legacy_resource(relative, before)
            if legacy_resource is None:
                version_overrides = _resource_overrides(old_version)
                legacy_resource = version_overrides.get(relative)
            if legacy_resource is None or before != _resource_bytes(legacy_resource):
                raise InstallerError(
                    f"cannot preserve adopted v{old_version} resource during upgrade: {relative}"
                )
            artifact["kind"] = "replace"
            artifact["before_resource"] = legacy_resource
        path_changes = []
        if before != after:
            path_changes.append(
                Change(
                    relative,
                    before,
                    after,
                    operation,
                    before_metadata=metadata,
                    after_metadata=metadata,
                )
            )
            changes.extend(path_changes)
        actions.append(_action(relative, path_changes, artifact))
        artifacts.append(artifact)

    new_paths = [path for path in set(blocks) | set(resources) if path not in old_artifacts]
    added_directories = _missing_parent_directories(repo, new_paths)
    created_directories = tuple(
        dict.fromkeys(
            [Path(value) for value in old_manifest["created_directories"]] + list(added_directories)
        )
    )

    preconditions = _unchanged_preconditions(repo, artifacts, changes)

    manifest = {
        "schema_version": "1",
        "installer_version": INSTALLER_VERSION,
        "profile": profile,
        "created_directories": [path.as_posix() for path in created_directories],
        "artifacts": artifacts,
    }
    _validate_manifest(manifest, Path("<planned upgrade manifest>"), resources=resources)
    manifest_bytes = _canonical_json(manifest)
    if recovery is None and not changes and manifest_bytes == old_manifest_bytes:
        return InstallPlan(
            "init",
            repo,
            trusted_root,
            profile,
            "unchanged",
            (),
            (),
            repository_preconditions=(repository_precondition,),
        )
    manifest_metadata = _read_file(repo, MANIFEST_PATH)[1]
    manifest_change = Change(
        MANIFEST_PATH,
        old_manifest_bytes,
        manifest_bytes,
        f"{operation} manifest",
        before_metadata=manifest_metadata,
        after_metadata=manifest_metadata,
    )
    changes.append(manifest_change)
    actions.append(
        _action(
            MANIFEST_PATH,
            [manifest_change],
            {"owned": True, "kind": "manifest"},
        )
    )

    receipt_bytes = _canonical_json(
        _receipt_document(
            repo,
            manifest,
            manifest_bytes,
            trusted_created_directories,
        )
    )
    receipt_action = f"{operation} trusted receipt"
    receipt_metadata = old_receipt_metadata
    trusted_directories: tuple[DirectoryRef, ...] = ()
    if recovery is not None:
        reason = "missing" if old_receipt_bytes is None else "stale"
        receipt_action = f"recover trusted receipt ({reason})"
        # The recovered anchor gets fresh metadata; the stale file's only role
        # is the precondition, and its bytes are preserved under a name the
        # identity check rejects, so it stays auditable without being trusted.
        receipt_metadata = _default_metadata(0o600)
        preconditions += recovery.preconditions
        trusted_directories = tuple(
            DirectoryRef(path, "trusted") for path in trusted_created_directories
        )
        if recovery.superseded_relative is not None:
            preserve_action = "preserve superseded trusted receipt"
            changes.append(
                _new_change(
                    recovery.superseded_relative,
                    None,
                    old_receipt_bytes,
                    preserve_action,
                    scope="trusted",
                    mode=0o600,
                )
            )
            actions.append(
                _operation_action(
                    recovery.superseded_relative,
                    preserve_action,
                    "trusted",
                    trusted_root,
                    before=None,
                    after=old_receipt_bytes,
                )
            )
    if old_receipt_bytes is None:
        receipt_change = _new_change(
            receipt_relative,
            None,
            receipt_bytes,
            receipt_action,
            scope="trusted",
            mode=0o600,
        )
    else:
        receipt_change = Change(
            receipt_relative,
            old_receipt_bytes,
            receipt_bytes,
            receipt_action,
            scope="trusted",
            before_metadata=old_receipt_metadata,
            after_metadata=receipt_metadata,
        )
    changes.append(receipt_change)
    actions.append(
        _operation_action(
            receipt_relative,
            receipt_action,
            "trusted",
            trusted_root,
            before=old_receipt_bytes,
            after=receipt_bytes,
        )
    )
    repo_directories = tuple(DirectoryRef(path) for path in added_directories)
    directory_actions = [
        _operation_action(directory.path, "create directory", directory.scope, trusted_root)
        for directory in repo_directories + trusted_directories
    ]
    return InstallPlan(
        "init",
        repo,
        trusted_root,
        profile,
        "planned",
        tuple(changes),
        tuple(directory_actions + actions),
        create_directories=repo_directories + trusted_directories,
        preconditions=preconditions,
        repository_preconditions=(repository_precondition,),
    )


def _retained_release_lock(current: bytes, packaged: bytes) -> bytes:
    """Return the lock bytes a refresh leaves in the repository.

    Only the verified launcher serves a published release lock as the lock
    resource; the ordinary CLI serves the packaged template, whose detached
    provenance is blank. Writing that template over a published lock breaks
    every later launcher call, so a plain refresh keeps the release lock of
    the installed version and refuses to replace any other.
    """
    current_lock = _split_lock(current)
    packaged_lock = _split_lock(packaged)
    if current_lock is None or not _published_provenance(current_lock[1]):
        return packaged
    if packaged_lock is not None and _published_provenance(packaged_lock[1]):
        return packaged
    if packaged_lock is not None and current_lock[0] == packaged_lock[0]:
        return current
    raise InstallerError(
        f"refusing to replace the published {current_lock[0]['package'].get('version')} "
        f"release lock in {_TOOLCHAIN_LOCK_PATH} with this package's unpublished "
        "template; run init through the verified launcher described in .agents/README.md"
    )


def _split_lock(content: bytes) -> tuple[dict[str, Any], list[object]] | None:
    """Split a lock into its contract and the provenance only a release carries.

    Mirrors verified_toolchain._lock_contract. The installer must not import
    the launcher: the pinned installer archive ships without it.
    """
    try:
        lock = json.loads(content)
        package = lock["package"]
        fields = [
            (package["reviewed_source"], "commit", "0" * 40),
            (package["wheel"], "sha256", "0" * 64),
            (package["wheel"], "embedded_lock_sha256", "0" * 64),
            *(
                (profile["distributions"]["multi-agentic"]["artifact"], "sha256", "0" * 64)
                for profile in lock["runtime_profiles"].values()
            ),
        ]
        provenance = [owner[key] for owner, key, _ in fields]
        for owner, key, blank in fields:
            owner[key] = blank
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None
    return lock, provenance


def _published_provenance(provenance: list[object]) -> bool:
    return all(isinstance(value, str) and value.strip("0") for value in provenance)


def plan_materialize_receipt(repo: Path, source_receipt: Path) -> InstallPlan:
    """Authenticate an installed manifest and bind its receipt to ``repo``.

    The source receipt remains intact. This lets an operator verify the new
    binding before separately retiring a rollout worktree or its historical
    receipt.
    """
    repo = _repository_root(repo)
    trusted_root = _git_common_dir(repo)
    manifest_file = repo / MANIFEST_PATH
    if not _path_exists(manifest_file):
        raise InstallerError("repository install manifest is missing")

    _require_clean_except(repo, set())
    manifest_bytes, manifest_metadata = _read_file(repo, MANIFEST_PATH)
    manifest = _load_manifest(
        manifest_bytes,
        manifest_file,
        permit_current_resource_drift=True,
    )
    _verify_manifest(repo, manifest)
    _require_installation_tracked_at_head(repo, manifest, manifest_bytes)
    repository_precondition = _repository_precondition(repo)

    source_relative = _trusted_receipt_relative(trusted_root, source_receipt)
    target_relative = _receipt_path(repo)
    if source_relative == target_relative:
        raise InstallerError("source receipt already belongs to the target repository path")

    (
        source_bytes,
        source_metadata,
        source_repository,
        trusted_created_directories,
    ) = _read_trusted_receipt(trusted_root, source_relative)
    expected_source = _canonical_json(
        _receipt_document(
            source_repository,
            manifest,
            manifest_bytes,
            trusted_created_directories,
        )
    )
    if source_bytes != expected_source:
        raise InstallerError(
            "source trusted receipt does not authenticate the target install manifest"
        )

    artifact_preconditions = _unchanged_preconditions(repo, manifest["artifacts"], ())
    preconditions = (
        FilePrecondition(MANIFEST_PATH, manifest_bytes, manifest_metadata),
        *artifact_preconditions,
        FilePrecondition(
            source_relative,
            source_bytes,
            source_metadata,
            scope="trusted",
        ),
    )
    if _path_exists(trusted_root / target_relative):
        target_bytes, target_metadata, _ = _require_trusted_receipt(
            repo,
            trusted_root,
            target_relative,
            manifest,
            manifest_bytes,
        )
        return InstallPlan(
            "receipt materialize",
            repo,
            trusted_root,
            str(manifest["profile"]),
            "unchanged",
            (),
            (),
            preconditions=(
                *preconditions,
                FilePrecondition(
                    target_relative,
                    target_bytes,
                    target_metadata,
                    scope="trusted",
                ),
            ),
            repository_preconditions=(repository_precondition,),
        )

    target_bytes = _canonical_json(
        _receipt_document(
            repo,
            manifest,
            manifest_bytes,
            trusted_created_directories,
        )
    )
    receipt_change = Change(
        target_relative,
        None,
        target_bytes,
        "materialize trusted receipt",
        scope="trusted",
        after_metadata=_default_metadata(0o600),
    )
    action = _operation_action(
        target_relative,
        "materialize trusted receipt",
        "trusted",
        trusted_root,
        before=None,
        after=target_bytes,
    )
    return InstallPlan(
        "receipt materialize",
        repo,
        trusted_root,
        str(manifest["profile"]),
        "planned",
        (receipt_change,),
        (action,),
        preconditions=preconditions,
        repository_preconditions=(repository_precondition,),
    )


def plan_uninit(repo: Path) -> InstallPlan:
    repo = _repository_root(repo)
    trusted_root = _git_common_dir(repo)
    manifest_file = repo / MANIFEST_PATH
    if not _path_exists(manifest_file):
        _require_clean_except(repo, set())
        return InstallPlan(
            "uninit", repo, trusted_root, None, "unchanged", (), (),
            repository_preconditions=(_repository_precondition(repo),),
        )

    manifest_bytes, manifest_metadata = _read_file(repo, MANIFEST_PATH)
    manifest = _load_manifest(
        manifest_bytes,
        manifest_file,
        permit_current_resource_drift=True,
    )
    allowed = _manifest_paths(manifest) | {MANIFEST_PATH.as_posix()}
    _require_clean_except(repo, allowed)
    receipt_relative = _receipt_path(repo)
    receipt_bytes, receipt_metadata, trusted_created_directories = _require_trusted_receipt(
        repo, trusted_root, receipt_relative, manifest, manifest_bytes
    )
    _verify_manifest(repo, manifest)
    repository_precondition = _repository_precondition(repo)

    changes: list[Change] = []
    actions: list[dict[str, Any]] = []
    for artifact in manifest["artifacts"]:
        relative = _artifact_path(artifact["path"])
        current, current_metadata = _read_file(repo, relative)
        kind = artifact["kind"]
        owned = bool(artifact["owned"])
        if kind == "block":
            fragment = artifact["fragment"].encode()
            restored = current[: -len(fragment)]
            change = Change(
                relative,
                current,
                restored,
                "restore",
                before_metadata=current_metadata,
                after_metadata=current_metadata,
            )
            changes.append(change)
            actions.append(_action(relative, [change], artifact))
        elif kind == "replace":
            restored = _resource_bytes(artifact["before_resource"])
            change = Change(
                relative,
                current,
                restored,
                "restore",
                before_metadata=current_metadata,
                after_metadata=current_metadata,
            )
            changes.append(change)
            actions.append(_action(relative, [change], artifact))
        elif owned:
            change = Change(
                relative,
                current,
                None,
                "remove",
                before_metadata=current_metadata,
            )
            changes.append(change)
            actions.append(_action(relative, [change], artifact))
        else:
            actions.append(_action(relative, [], artifact))

    preconditions = _unchanged_preconditions(repo, manifest["artifacts"], changes)

    manifest_change = Change(
        MANIFEST_PATH,
        manifest_bytes,
        None,
        "remove",
        before_metadata=manifest_metadata,
    )
    changes.append(manifest_change)
    actions.append(
        _action(
            MANIFEST_PATH,
            [manifest_change],
            {"owned": True, "kind": "manifest"},
        )
    )
    changes.append(
        Change(
            receipt_relative,
            receipt_bytes,
            None,
            "remove trusted receipt",
            scope="trusted",
            before_metadata=receipt_metadata,
        )
    )
    remove_directories = _removable_directories(
        repo,
        [Path(value) for value in manifest["created_directories"]],
        changes,
    )
    remove_directories += _removable_directories(
        trusted_root,
        list(trusted_created_directories),
        changes,
        scope="trusted",
    )
    actions.append(
        _operation_action(
            receipt_relative,
            "remove trusted receipt",
            "trusted",
            trusted_root,
            before=receipt_bytes,
            after=None,
        )
    )
    actions.extend(
        _operation_action(
            directory.path,
            "remove directory",
            directory.scope,
            trusted_root,
        )
        for directory in remove_directories
    )
    plan = InstallPlan(
        "uninit",
        repo,
        trusted_root,
        str(manifest["profile"]),
        "planned",
        tuple(changes),
        tuple(actions),
        remove_directories=remove_directories,
        preconditions=preconditions,
        repository_preconditions=(repository_precondition,),
    )
    _register_uninit_plan(plan)
    return plan


def apply_plan(plan: InstallPlan) -> dict[str, Any]:
    """Apply a fully prepared plan and restore exact prior state on failure."""
    transaction = None
    try:
        _preflight_plan(plan)
        if not (plan.changes or plan.create_directories or plan.remove_directories):
            return plan.result(applied=True)
        transaction = _begin_installer_transaction(plan)
        return _apply_preflighted_plan(plan, transaction)
    finally:
        _forget_init_plan(plan)
        if transaction is None or transaction.active:
            _finish_installer_transaction(transaction)


def _record_lifecycle_change(
    transaction: _InstallerTransaction | None,
    item: Change | DirectoryRef,
    marker: _FilesystemMarker | None,
    *,
    restoring: bool = False,
) -> None:
    if transaction is None or item.scope != "repo":
        return
    _check_installer_transaction(transaction, transaction.repo)
    plan = transaction.plan
    if isinstance(item, Change) and item.path == Path(".agents/toolchain-lock.json"):
        if not any(item is change for change in plan.changes):
            raise InstallerError("invalid verified lock transition")
        if restoring:
            if not transaction.lock_changed or marker is None or item.before is None:
                raise InstallerError("invalid verified lock restoration")
            content = item.before
        else:
            if transaction.lock_changed or (item.after is None) != (marker is None):
                raise InstallerError("invalid verified lock mutation")
            content = item.after
        transaction.lock_marker = _verified_lock_marker(marker) if marker is not None else None
        transaction.lock_sha256 = _sha256(content) if content is not None else None
        transaction.lock_removed = content is None
        transaction.lock_changed = not restoring
    elif isinstance(item, DirectoryRef) and item.path == Path(".agents"):
        if not any(item is directory for directory in plan.remove_directories):
            raise InstallerError("invalid verified parent transition")
        if restoring:
            if not transaction.agents_removed or marker is None:
                raise InstallerError("invalid verified parent restoration")
            transaction.agents_identity = ":".join(str(value) for value in (
                marker.device, marker.inode, marker.mode, marker.uid,
            ))
        elif transaction.agents_removed or not transaction.lock_removed:
            raise InstallerError("invalid verified parent removal")
        transaction.agents_removed = not restoring


def _verified_lock_marker(marker: _FilesystemMarker) -> str:
    return ":".join(str(value) for value in (
        marker.device, marker.inode, marker.mode, marker.uid, marker.links,
        marker.size, marker.modified_ns, marker.changed_ns,
    ))


def _rebind_migration_rollback(
    plan: InstallPlan, change: Change, marker: _FilesystemMarker | None,
    recovery: _InitRecovery | None, roots: dict[str, _BoundRoot], applied: _AppliedChange,
) -> None:
    """Rebind a recreated original lock, never a new digest or missing lock.

    This runs only after the journal-owned reversal and exact bytes/metadata
    check. Init migration has no uninstall capability and needs none: its
    original authenticated digest and all other bindings stay unchanged.
    """
    if (
        not os.environ.get("AGENTIC_VERIFIED_REPO")
        or change.scope != "repo" or change.path != Path(".agents/toolchain-lock.json")
        or change.before is None
    ):
        return
    if recovery is None:
        raise InstallerError("restored lock lacks authenticated recovery journal")
    _check_init_recovery(recovery, plan, roots, applied)
    if (
        plan.command != "init" or str(plan.repo) != os.environ["AGENTIC_VERIFIED_REPO"]
        or marker is None
        or _sha256(change.before) != os.environ.get("AGENTIC_VERIFIED_REPO_LOCK_SHA256")
        or os.environ.get("AGENTIC_VERIFIED_REPO_LOCK_STATE") not in {"present", "migration-existing"}
    ):
        raise InstallerError("cannot rebind unauthenticated restored repository lock")
    os.environ["AGENTIC_VERIFIED_REPO_LOCK_MARKER"] = _verified_lock_marker(marker)


def _apply_preflighted_plan(
    plan: InstallPlan, transaction: _InstallerTransaction | None
) -> dict[str, Any]:
    roots = _bind_mutation_roots(plan)
    completed: list[_AppliedChange] = []
    created_directories: list[_AppliedDirectory] = []
    removed_directories: list[_AppliedDirectory] = []
    recovery = None
    try:
        directory_metadata = {
            directory: _directory_metadata_at(roots[directory.scope], directory.path)
            for directory in plan.remove_directories
        }
        _preflight_repository_preconditions(plan, exact_status=True, transaction=transaction)
        recovery = _arm_init_recovery(plan, roots)
        for directory in plan.create_directories:
            _preflight_repository_preconditions(plan, exact_status=False, transaction=transaction)
            root = roots[directory.scope]
            try:
                marker = _create_directory_at(root, directory.path)
            except _MutationAppliedError as mutation:
                created_directories.append(_AppliedDirectory(
                    directory, mutation.marker,
                    outcome="applied" if mutation.marker is not None else "uncertain",
                ))
                raise
            created_directories.append(_AppliedDirectory(directory, marker))
            _preflight_repository_preconditions(plan, exact_status=False, transaction=transaction)
        for change in plan.changes:
            _preflight_repository_preconditions(plan, exact_status=False, transaction=transaction)
            if change.path == MANIFEST_PATH or change.scope == "trusted":
                _preflight_preconditions(plan)
            root = roots[change.scope]
            expected = _preflight_change_at(root, change)
            try:
                marker = _replace_at(
                    root,
                    change.path,
                    change.after,
                    change.after_metadata,
                    expected=expected,
                    create_only=change.before is None,
                )
            except _MutationAppliedError as mutation:
                outcome = "applied" if change.after is None or mutation.marker is not None else "uncertain"
                completed.append(_AppliedChange(change, mutation.marker, outcome))
                if outcome == "applied":
                    _record_lifecycle_change(transaction, change, mutation.marker)
                raise
            else:
                completed.append(_AppliedChange(change, marker))
                _record_lifecycle_change(transaction, change, marker)
            _preflight_repository_preconditions(plan, exact_status=False, transaction=transaction)
        for directory in plan.remove_directories:
            _preflight_repository_preconditions(plan, exact_status=False, transaction=transaction)
            root = roots[directory.scope]
            metadata = _directory_metadata_at(root, directory.path)
            original_metadata = directory_metadata[directory]
            if (metadata.mode, metadata.uid, metadata.gid, metadata.xattrs) != (
                original_metadata.mode, original_metadata.uid,
                original_metadata.gid, original_metadata.xattrs,
            ):
                raise InstallerError(f"directory metadata changed during apply: {directory.path}")
            expected = _preflight_directory_at(root, directory.path, must_exist=True)
            assert expected is not None
            try:
                _remove_directory_at(root, directory.path, expected=expected)
            except _MutationAppliedError:
                removed_directories.append(_AppliedDirectory(directory, expected, directory_metadata[directory]))
                _record_lifecycle_change(transaction, directory, None)
                raise
            removed_directories.append(_AppliedDirectory(directory, expected, directory_metadata[directory]))
            _record_lifecycle_change(transaction, directory, None)
            _preflight_repository_preconditions(plan, exact_status=False, transaction=transaction)
    except Exception as exc:
        rollback_errors: list[str] = []
        journal = tuple(removed_directories + completed + created_directories)
        if recovery is not None and journal:
            _activate_init_recovery(recovery, journal)

        def recovery_preflight(applied: _AppliedChange | _AppliedDirectory) -> None:
            _preflight_recovery_preconditions(plan, transaction, recovery, roots, applied)
        for applied in reversed(removed_directories):
            try:
                recovery_preflight(applied)
                root = roots[applied.directory.scope]
                reverse_error = None
                try:
                    marker = _create_directory_at(root, applied.directory.path, metadata=applied.metadata)
                except _MutationAppliedError as mutation:
                    marker = mutation.marker
                    reverse_error = mutation
                    if marker is None or _directory_metadata_at(root, applied.directory.path) != applied.metadata:
                        raise InstallerError("directory restoration outcome uncertain") from mutation
                _record_lifecycle_change(transaction, applied.directory, marker, restoring=True)
                recovery_preflight(applied)
                if reverse_error is not None:
                    raise InstallerError(f"restored directory durability uncertain: {reverse_error}")
            except Exception as rollback_exc:  # pragma: no cover - catastrophic path
                rollback_errors.append(f"{applied.directory.path}: {rollback_exc}")
        for applied in reversed(completed):
            change = applied.change
            try:
                if applied.outcome != "applied":
                    raise InstallerError("mutation outcome uncertain; preserving target")
                recovery_preflight(applied)
                root = roots[change.scope]
                current = _preflight_expected_at(
                    root,
                    change.path,
                    change.after,
                    change.after_metadata,
                )
                if current != applied.marker:
                    raise InstallerError(
                        f"managed artifact changed before rollback: {change.path}"
                    )
                reverse_error = None
                try:
                    marker = _replace_at(
                        root,
                        change.path,
                        change.before,
                        change.before_metadata,
                        expected=current,
                        create_only=change.after is None,
                    )
                except _MutationAppliedError as mutation:
                    marker = mutation.marker
                    reverse_error = mutation
                    if change.before is not None and marker is None:
                        raise InstallerError("artifact restoration outcome uncertain") from mutation
                restored = _preflight_expected_at(root, change.path, change.before, change.before_metadata)
                if marker != restored:
                    raise InstallerError(f"restored artifact changed: {change.path}")
                if transaction is None:
                    _rebind_migration_rollback(plan, change, marker, recovery, roots, applied)
                _record_lifecycle_change(transaction, change, marker, restoring=True)
                recovery_preflight(applied)
                if reverse_error is not None:
                    raise InstallerError(f"restored artifact durability uncertain: {reverse_error}")
            except Exception as rollback_exc:  # pragma: no cover - catastrophic path
                rollback_errors.append(f"{change.path}: {rollback_exc}")
        for applied in reversed(created_directories):
            try:
                if applied.outcome != "applied" or applied.marker is None:
                    raise InstallerError("mutation outcome uncertain; preserving directory")
                recovery_preflight(applied)
                root = roots[applied.directory.scope]
                current = _preflight_directory_at(
                    root, applied.directory.path, must_exist=True
                )
                if current is None or not _same_directory_binding(
                    current, applied.marker
                ):
                    raise InstallerError(
                        f"managed directory changed before rollback: {applied.directory.path}"
                    )
                _remove_directory_at(root, applied.directory.path, expected=current)
                recovery_preflight(applied)
            except Exception as rollback_exc:  # pragma: no cover - catastrophic path
                rollback_errors.append(f"{applied.directory.path}: {rollback_exc}")
        # Restored children change directory timestamps. Restore the original
        # directory metadata last, through the rebound, owned descriptors.
        for applied in removed_directories:
            try:
                recovery_preflight(applied)
                assert applied.metadata is not None
                _restore_directory_metadata_at(roots[applied.directory.scope], applied.directory.path, applied.metadata)
                recovery_preflight(applied)
            except Exception as rollback_exc:
                rollback_errors.append(f"{applied.directory.path}: {rollback_exc}")
        # Revocation precedes strict verification. Owned restoration and trust
        # verification are independent outcomes; drift never becomes authority.
        _revoke_init_recovery(recovery)
        if transaction is not None:
            _finish_installer_transaction(transaction)
        verification_error = None
        try:
            _preflight_repository_core(plan, exact_status=False)
        except Exception as final_exc:
            verification_error = str(final_exc)
        suffix = ""
        if verification_error is not None:
            suffix += f"; ordinary verification failed: {verification_error}"
        if rollback_errors:
            suffix += f"; rollback incomplete or uncertain: {'; '.join(rollback_errors)}"
        else:
            suffix += "; installer-owned state restored"
        if isinstance(exc, InstallerError):
            raise InstallerError(f"{exc}{suffix}") from exc
        message = "apply failed" if rollback_errors else "apply failed and was rolled back"
        raise InstallerError(f"{message}: {exc}{suffix}") from exc
    finally:
        _revoke_init_recovery(recovery)
        _close_mutation_roots(roots)
    return plan.result(applied=True)


def format_human(plan: InstallPlan, *, applied: bool) -> str:
    mode = "APPLY" if applied else "DRY-RUN"
    status = "applied" if applied and plan.changes else plan.status
    lines = [f"[{plan.command}] {mode} {status} — {plan.repo}"]
    for action in plan.actions:
        lines.append(f"{action['action']:>9}  {action['path']}")
        if not applied and action.get("diff"):
            lines.extend(f"  {line}" for line in action["diff"].splitlines())
    return "\n".join(lines)


def _plan_managed_block(repo: Path, relative: Path, block: str) -> tuple[Change, dict[str, Any]]:
    target = repo / relative
    if _path_exists(target):
        before, before_metadata = _read_file(repo, relative)
    else:
        _inspect_managed_path(repo, relative)
        before, before_metadata = None, None
    try:
        text = before.decode("utf-8") if before is not None else ""
    except UnicodeDecodeError as exc:
        raise InstallerError(f"managed instruction file is not UTF-8: {relative}") from exc
    if BLOCK_START in text or BLOCK_END in text:
        raise InstallerError(f"unmanaged or incomplete managed block already exists: {relative}")
    fragment_text = _managed_fragment(text, block)
    after = (before or b"") + fragment_text.encode()
    artifact = {
        "path": relative.as_posix(),
        "kind": "file" if before is None else "block",
        "owned": before is None,
        "before_sha256": _sha256(before) if before is not None else None,
        "after_sha256": _sha256(after),
    }
    if before is not None:
        artifact["fragment"] = fragment_text
    after_metadata = before_metadata or _default_metadata(0o644)
    return (
        Change(
            relative,
            before,
            after,
            "create" if before is None else "append",
            before_metadata=before_metadata,
            after_metadata=after_metadata,
        ),
        artifact,
    )


def _managed_fragment(existing: str, block: str) -> str:
    separator = "" if not existing else ("\n" if existing.endswith("\n") else "\n\n")
    return f"{separator}{BLOCK_START}\n{block.rstrip()}\n{BLOCK_END}\n"


def _plan_file(repo: Path, relative: Path, content: bytes) -> tuple[list[Change], dict[str, Any]]:
    target = repo / relative
    if _path_exists(target):
        before, before_metadata = _read_file(repo, relative)
    else:
        _inspect_managed_path(repo, relative)
        before, before_metadata = None, None
    if before is not None and before != content:
        legacy_resource = _matching_legacy_resource(relative, before)
        if legacy_resource is None:
            raise InstallerError(f"existing unmanaged artifact differs: {relative}")
        artifact = {
            "path": relative.as_posix(),
            "kind": "replace",
            "owned": False,
            "before_sha256": _sha256(before),
            "after_sha256": _sha256(content),
            "before_resource": legacy_resource,
        }
        return [
            Change(
                relative,
                before,
                content,
                "migrate",
                before_metadata=before_metadata,
                after_metadata=before_metadata,
            )
        ], artifact
    owned = before is None
    artifact = {
        "path": relative.as_posix(),
        "kind": "file",
        "owned": owned,
        "before_sha256": _sha256(before) if before is not None else None,
        "after_sha256": _sha256(content),
    }
    if owned:
        return [
            Change(
                relative,
                None,
                content,
                "create",
                after_metadata=_default_metadata(0o644),
            )
        ], artifact
    return [], artifact


def _matching_legacy_resource(relative: Path, content: bytes) -> str | None:
    for resource_name in _LEGACY_RESOURCE_MIGRATIONS.get(relative, ()):
        if content == _resource_bytes(resource_name):
            return resource_name
    return None


def _unchanged_preconditions(
    repo: Path,
    artifacts: Iterable[Mapping[str, Any]],
    changes: Iterable[Change],
) -> tuple[FilePrecondition, ...]:
    changed_paths = {change.path for change in changes if change.scope == "repo"}
    result: list[FilePrecondition] = []
    for artifact in artifacts:
        relative = _artifact_path(artifact["path"])
        if relative in changed_paths:
            continue
        content, metadata = _read_file(repo, relative)
        result.append(FilePrecondition(relative, content, metadata))
    return tuple(result)


def _instruction_blocks(
    installer_version: str = INSTALLER_VERSION,
) -> dict[Path, str]:
    result: dict[Path, str] = {}
    for relative, resource_name in _INSTRUCTION_RESOURCES.items():
        if installer_version == "1":
            resource_name = _V1_RESOURCE_OVERRIDES.get(relative, resource_name)
        elif installer_version == "2":
            resource_name = _V2_RESOURCE_OVERRIDES.get(relative, resource_name)
        elif installer_version == "3":
            resource_name = _V3_RESOURCE_OVERRIDES.get(relative, resource_name)
        content = _resource_bytes(resource_name)
        try:
            result[relative] = content.decode("utf-8")
        except UnicodeDecodeError as exc:  # pragma: no cover - package corruption
            raise InstallerError(f"packaged resource is not UTF-8: {resource_name}") from exc
    return result


def _profile_resources(
    profile: str, installer_version: str = INSTALLER_VERSION
) -> dict[Path, bytes]:
    mapping = dict(_COORDINATION_RESOURCES)
    if profile == "review":
        mapping.update(_REVIEW_RESOURCES)
    if installer_version in {"1", "2"}:
        overrides = _resource_overrides(installer_version)
        mapping = {
            path: overrides.get(path, resource_name)
            for path, resource_name in mapping.items()
            if path not in (_POST_V2_RESOURCES | _V4_ONLY_RESOURCES)
        }
    elif installer_version == "3":
        mapping = {
            path: _V3_RESOURCE_OVERRIDES.get(path, resource_name)
            for path, resource_name in mapping.items()
            if path not in _V4_ONLY_RESOURCES
        }
    return {path: _resource_bytes(name) for path, name in mapping.items()}


def _resource_overrides(installer_version: str) -> Mapping[Path, str]:
    return {
        "1": _V1_RESOURCE_OVERRIDES,
        "2": _V2_RESOURCE_OVERRIDES,
        "3": _V3_RESOURCE_OVERRIDES,
    }.get(installer_version, {})


def _resource_bytes(name: str) -> bytes:
    try:
        return files("agentic_task.resources").joinpath(name).read_bytes()
    except OSError as exc:  # pragma: no cover - package corruption
        raise InstallerError(f"could not read packaged installer resource: {name}") from exc


def _load_manifest(
    content: bytes,
    path: Path,
    *,
    permit_current_resource_drift: bool = False,
) -> dict[str, Any]:
    try:
        manifest = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallerError(f"invalid install manifest: {path}") from exc
    _validate_manifest(
        manifest,
        path,
        permit_current_resource_drift=permit_current_resource_drift,
    )
    return manifest


def _validate_manifest(
    manifest: object,
    path: Path,
    *,
    permit_current_resource_drift: bool = False,
    resources: Mapping[Path, bytes] | None = None,
) -> None:
    if not isinstance(manifest, dict):
        raise InstallerError(f"invalid install manifest: {path}")
    if set(manifest) != {
        "schema_version",
        "installer_version",
        "profile",
        "created_directories",
        "artifacts",
    }:
        raise InstallerError(f"unsupported install manifest shape: {path}")
    installer_version = manifest["installer_version"]
    if manifest["schema_version"] != "1" or installer_version not in SUPPORTED_INSTALLER_VERSIONS:
        raise InstallerError(f"unsupported install manifest version: {path}")
    profile = manifest["profile"]
    if profile not in PROFILES:
        raise InstallerError(f"unsupported install profile in manifest: {profile}")
    artifacts = manifest["artifacts"]
    if not isinstance(artifacts, list):
        raise InstallerError(f"invalid artifacts in install manifest: {path}")
    artifact_paths: list[str] = []
    blocks = _instruction_blocks(installer_version)
    if resources is None:
        resources = _profile_resources(profile, installer_version)
    allowed_paths = {path.as_posix() for path in set(blocks) | set(resources)}
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise InstallerError(f"invalid artifact in install manifest: {path}")
        relative = _artifact_path(artifact.get("path"))
        artifact_paths.append(relative.as_posix())
        expected_keys = {"path", "kind", "owned", "before_sha256", "after_sha256"}
        if artifact.get("kind") == "block":
            expected_keys.add("fragment")
        elif artifact.get("kind") == "replace":
            expected_keys.add("before_resource")
        if set(artifact) != expected_keys:
            raise InstallerError(f"invalid artifact shape for {relative}")
        if not isinstance(artifact.get("owned"), bool):
            raise InstallerError(f"invalid artifact ownership for {relative}")
        before_digest = artifact.get("before_sha256")
        after_digest = artifact.get("after_sha256")
        if before_digest is not None and not _is_digest(before_digest):
            raise InstallerError(f"invalid prior digest for {relative}")
        if not _is_digest(after_digest):
            raise InstallerError(f"invalid artifact digest for {relative}")
        if permit_current_resource_drift and installer_version == INSTALLER_VERSION:
            _validate_stale_current_artifact(artifact, relative, blocks, resources)
        elif relative in blocks:
            _validate_instruction_artifact(artifact, relative, blocks[relative])
        elif relative in resources:
            _validate_resource_artifact(artifact, relative, resources[relative])
        else:
            raise InstallerError(f"artifact path is outside profile allowlist: {relative}")
    if set(artifact_paths) != allowed_paths or len(artifact_paths) != len(allowed_paths):
        raise InstallerError("install manifest must contain each profile artifact exactly once")

    directories = manifest["created_directories"]
    if not isinstance(directories, list) or not all(
        isinstance(value, str) for value in directories
    ):
        raise InstallerError(f"invalid created directory list: {path}")
    allowed_directories = _REVIEW_DIRECTORIES if profile == "review" else _COORDINATION_DIRECTORIES
    if installer_version in {"1", "2"}:
        allowed_directories = allowed_directories - {".agents/handoffs"}
    if len(directories) != len(set(directories)):
        raise InstallerError(f"duplicate created directory in manifest: {path}")
    for value in directories:
        relative = _artifact_path(value)
        if relative.as_posix() not in allowed_directories:
            raise InstallerError(f"created directory is outside profile allowlist: {relative}")


def _validate_stale_current_artifact(
    artifact: Mapping[str, Any],
    relative: Path,
    blocks: Mapping[Path, str],
    resources: Mapping[Path, bytes],
) -> None:
    """Validate rollback semantics for an authenticated older v4 manifest.

    Exact current resource bytes are intentionally not required here. The
    owner-only trusted receipt authenticates the complete manifest before any
    plan can mutate the repository, while this check preserves every rollback
    invariant needed to refresh the managed bytes safely.
    """

    owned = artifact["owned"]
    kind = artifact["kind"]
    before_digest = artifact["before_sha256"]
    if relative in blocks:
        if owned:
            if kind != "file" or before_digest is not None:
                raise InstallerError(f"invalid owned instruction artifact: {relative}")
            return
        fragment = artifact.get("fragment")
        if (
            kind != "block"
            or not _is_digest(before_digest)
            or not isinstance(fragment, str)
            or fragment.count(BLOCK_START) != 1
            or fragment.count(BLOCK_END) != 1
            or not fragment.endswith(f"{BLOCK_END}\n")
        ):
            raise InstallerError(f"invalid managed instruction block: {relative}")
        return
    if relative not in resources:
        raise InstallerError(f"artifact path is outside profile allowlist: {relative}")
    if kind == "replace":
        resource_name = artifact.get("before_resource")
        if (
            owned
            or not isinstance(resource_name, str)
            or resource_name not in _LEGACY_RESOURCE_MIGRATIONS.get(relative, ())
            or before_digest != _sha256(_resource_bytes(resource_name))
        ):
            raise InstallerError(f"invalid legacy resource migration: {relative}")
        return
    if kind != "file":
        raise InstallerError(f"invalid packaged resource artifact: {relative}")
    if owned:
        if before_digest is not None:
            raise InstallerError(f"invalid owned resource artifact: {relative}")
    elif before_digest != artifact["after_sha256"]:
        raise InstallerError(f"invalid adopted resource artifact: {relative}")


def _validate_instruction_artifact(artifact: Mapping[str, Any], relative: Path, block: str) -> None:
    owned = artifact["owned"]
    if owned:
        expected = _managed_fragment("", block).encode()
        if (
            artifact["kind"] != "file"
            or artifact["before_sha256"] is not None
            or artifact["after_sha256"] != _sha256(expected)
        ):
            raise InstallerError(f"invalid owned instruction artifact: {relative}")
        return
    valid_fragments = {
        _managed_fragment("", block),
        _managed_fragment("text", block),
        _managed_fragment("text\n", block),
    }
    if (
        artifact["kind"] != "block"
        or not _is_digest(artifact["before_sha256"])
        or artifact["fragment"] not in valid_fragments
    ):
        raise InstallerError(f"invalid managed instruction block: {relative}")


def _validate_resource_artifact(
    artifact: Mapping[str, Any], relative: Path, content: bytes
) -> None:
    expected = _sha256(content)
    before_digest = artifact["before_sha256"]
    if artifact["kind"] == "replace":
        resource_name = artifact.get("before_resource")
        if (
            artifact["owned"]
            or not isinstance(resource_name, str)
            or resource_name not in _LEGACY_RESOURCE_MIGRATIONS.get(relative, ())
        ):
            raise InstallerError(f"invalid legacy resource migration: {relative}")
        legacy_content = _resource_bytes(resource_name)
        if before_digest != _sha256(legacy_content) or artifact["after_sha256"] != expected:
            raise InstallerError(f"invalid legacy resource migration: {relative}")
        return
    if artifact["kind"] != "file" or artifact["after_sha256"] != expected:
        raise InstallerError(f"invalid packaged resource artifact: {relative}")
    if artifact["owned"]:
        if before_digest is not None:
            raise InstallerError(f"invalid owned resource artifact: {relative}")
    elif before_digest != expected:
        raise InstallerError(f"invalid adopted resource artifact: {relative}")


def _verify_manifest(repo: Path, manifest: Mapping[str, Any]) -> None:
    for artifact in manifest["artifacts"]:
        relative = _artifact_path(artifact["path"])
        content, _ = _read_file(repo, relative)
        if artifact["kind"] == "block":
            # Repository text before the block may change, but the managed
            # suffix must retain the file's only pair of block markers.
            fragment = artifact["fragment"].encode()
            if not fragment or not content.endswith(fragment):
                raise InstallerError(f"managed block is not the expected suffix: {relative}")
            if content.count(BLOCK_START.encode()) != 1 or content.count(BLOCK_END.encode()) != 1:
                raise InstallerError(
                    f"managed artifact is not a packaged rendering: {relative}; "
                    "duplicate managed block markers"
                )
        elif _sha256(content) != artifact["after_sha256"]:
            raise InstallerError(f"managed artifact drifted: {relative}")


def _receipt_document(
    repo: Path,
    manifest: Mapping[str, Any],
    manifest_bytes: bytes,
    trusted_created_directories: Iterable[Path],
) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "installer_version": manifest["installer_version"],
        "repository": str(repo),
        "profile": manifest["profile"],
        "manifest_sha256": _sha256(manifest_bytes),
        "created_directories": list(manifest["created_directories"]),
        "trusted_created_directories": [path.as_posix() for path in trusted_created_directories],
        "artifacts": [
            {
                "path": artifact["path"],
                "kind": artifact["kind"],
                "owned": artifact["owned"],
                "before_sha256": artifact["before_sha256"],
                "after_sha256": artifact["after_sha256"],
                "fragment_sha256": _sha256(artifact["fragment"].encode())
                if "fragment" in artifact
                else None,
            }
            for artifact in manifest["artifacts"]
        ],
    }


def _plan_receipt_recovery(
    repo: Path,
    trusted_root: Path,
    receipt_relative: Path,
    manifest: Mapping[str, Any],
    manifest_bytes: bytes,
) -> tuple[_ReceiptRecovery, bytes | None, FileMetadata | None, tuple[Path, ...]] | None:
    """Rebuild receipt trust from packaged bytes under the installer-v4 placeholder lock.

    A missing receipt (a fresh clone or linked worktree) or a valid receipt for
    this path that records another manifest leaves the repository unable to
    vouch for its own manifest. Only under the byte-exact placeholder lock, which
    the launcher admits for exactly init --apply, is trust rebuilt from what the
    package can vouch for instead. Returns None when that does not apply, so the
    original refusal stands; any other failure is raised.
    """
    if manifest["installer_version"] != INSTALLER_VERSION:
        return None
    if _TOOLCHAIN_LOCK_PATH.as_posix() not in _manifest_paths(manifest):
        return None
    lock_bytes, _ = _read_file(repo, _TOOLCHAIN_LOCK_PATH)
    if lock_bytes != _resource_bytes(_INSTALLER_V4_PLACEHOLDER_LOCK):
        return None
    # Every v4 installer writes the manifest canonically, so any other byte
    # form was edited. Block digests are not compared: the text above a block
    # belongs to the repository, and the refresh re-records them.
    if manifest_bytes != _canonical_json(manifest):
        raise InstallerError("installer manifest is not in canonical form")
    _require_clean_except(repo, set())
    _verify_manifest(repo, manifest)
    _require_packaged_artifact_bytes(repo, manifest)
    _require_installation_tracked_at_head(repo, manifest, manifest_bytes)
    stale_bytes: bytes | None = None
    stale_metadata: FileMetadata | None = None
    superseded_relative: Path | None = None
    preconditions: tuple[FilePrecondition, ...] = ()
    if _path_exists(trusted_root / receipt_relative):
        stale_bytes, stale_metadata, _, _ = _read_trusted_receipt(trusted_root, receipt_relative)
        superseded_relative = receipt_relative.with_name(
            f"{receipt_relative.stem}.superseded.{_sha256(stale_bytes)}.json"
        )
        if _path_exists(trusted_root / superseded_relative):
            preserved, preserved_metadata = _read_file(trusted_root, superseded_relative)
            if preserved != stale_bytes:
                raise InstallerError(
                    "superseded trusted receipt already exists with different content"
                )
            preconditions = (
                FilePrecondition(superseded_relative, preserved, preserved_metadata, "trusted"),
            )
            superseded_relative = None
    trusted_created_directories = tuple(
        _missing_parent_directories(
            trusted_root,
            [receipt_relative],
            enforce_repo_metadata=False,
        )
    )
    return (
        _ReceiptRecovery(superseded_relative, preconditions),
        stale_bytes,
        stale_metadata,
        trusted_created_directories,
    )


def _require_packaged_artifact_bytes(repo: Path, manifest: Mapping[str, Any]) -> None:
    """Require every managed file to equal the current packaged rendering or a pinned snapshot."""
    blocks = _instruction_blocks()
    resources = _profile_resources(str(manifest["profile"]))
    for artifact in manifest["artifacts"]:
        relative = _artifact_path(artifact["path"])
        content, _ = _read_file(repo, relative)
        if relative in blocks:
            prefix = b""
            if not artifact["owned"]:
                prefix = content[: max(len(content) - len(artifact["fragment"].encode()), 0)]
            try:
                text = prefix.decode("utf-8")
            except UnicodeDecodeError:
                accepted = False
            else:
                renderings = [blocks[relative]] + [
                    _resource_bytes(name).decode("utf-8")
                    for name in _LEGACY_BLOCK_RENDERINGS.get(relative, ())
                ]
                accepted = (
                    BLOCK_START not in text
                    and BLOCK_END not in text
                    and any(
                        content == prefix + _managed_fragment(text, block).encode()
                        for block in renderings
                    )
                )
        else:
            accepted = content == resources.get(relative) or (
                _matching_legacy_resource(relative, content) is not None
            )
        if not accepted:
            raise InstallerError(f"managed artifact is not a packaged rendering: {relative}")


def _require_trusted_receipt(
    repo: Path,
    trusted_root: Path,
    receipt_relative: Path,
    manifest: Mapping[str, Any],
    manifest_bytes: bytes,
) -> tuple[bytes, FileMetadata, tuple[Path, ...]]:
    if not _path_exists(trusted_root / receipt_relative):
        raise InstallerError(
            "trusted installer receipt is missing; refuse to trust repository-owned manifest"
        )
    receipt_bytes, metadata, receipt_repository, trusted_directories = _read_trusted_receipt(
        trusted_root,
        receipt_relative,
    )
    if receipt_repository != repo:
        raise InstallerError(
            "trusted installer receipt does not match repository manifest; refusing rollback"
        )
    expected = _canonical_json(
        _receipt_document(
            repo,
            manifest,
            manifest_bytes,
            trusted_directories,
        )
    )
    if receipt_bytes != expected:
        raise InstallerError(
            "trusted installer receipt does not match repository manifest; refusing rollback"
        )
    return receipt_bytes, metadata, trusted_directories


def _trusted_receipt_relative(trusted_root: Path, receipt: Path) -> Path:
    if not receipt.is_absolute():
        raise InstallerError("source trusted receipt path must be absolute")
    normalized = Path(os.path.normpath(str(receipt)))
    if normalized != receipt:
        raise InstallerError("source trusted receipt path must be normalized")
    receipt_directory = trusted_root / "agentic-task" / "receipts"
    if receipt.parent != receipt_directory:
        raise InstallerError(
            "source trusted receipt must be directly inside the target Git common directory"
        )
    try:
        return receipt.relative_to(trusted_root)
    except ValueError as exc:  # pragma: no cover - guarded by the parent equality
        raise InstallerError(
            "source trusted receipt must be inside the target Git common directory"
        ) from exc


def _read_trusted_receipt(
    trusted_root: Path,
    receipt_relative: Path,
) -> tuple[bytes, FileMetadata, Path, tuple[Path, ...]]:
    receipt_bytes, metadata = _read_file(trusted_root, receipt_relative)
    if metadata.mode != 0o600:
        raise InstallerError("trusted installer receipt must have mode 0600")
    try:
        receipt = json.loads(receipt_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallerError("trusted installer receipt is invalid") from exc
    if not isinstance(receipt, dict):
        raise InstallerError("trusted installer receipt is invalid")
    repository_value = receipt.get("repository")
    if not isinstance(repository_value, str):
        raise InstallerError("trusted installer receipt repository identity is invalid")
    receipt_repository = Path(repository_value)
    if (
        not receipt_repository.is_absolute()
        or str(receipt_repository) != repository_value
        or Path(os.path.normpath(repository_value)) != receipt_repository
    ):
        raise InstallerError("trusted installer receipt repository identity is invalid")
    if _receipt_path(receipt_repository) != receipt_relative:
        raise InstallerError("trusted installer receipt filename does not match its identity")
    trusted_values = receipt.get("trusted_created_directories")
    if not isinstance(trusted_values, list) or not all(
        isinstance(value, str) for value in trusted_values
    ):
        raise InstallerError("trusted installer receipt directory journal is invalid")
    trusted_directories = tuple(_artifact_path(value) for value in trusted_values)
    allowed_directories = {Path("agentic-task"), Path("agentic-task/receipts")}
    if len(trusted_directories) != len(set(trusted_directories)) or not set(
        trusted_directories
    ).issubset(allowed_directories):
        raise InstallerError("trusted installer receipt directory journal is invalid")
    return receipt_bytes, metadata, receipt_repository, trusted_directories


def _require_installation_tracked_at_head(
    repo: Path,
    manifest: Mapping[str, Any],
    manifest_bytes: bytes,
) -> None:
    expected = {MANIFEST_PATH.as_posix(): manifest_bytes}
    for artifact in manifest["artifacts"]:
        relative = _artifact_path(artifact["path"])
        content, _ = _read_file(repo, relative)
        expected[relative.as_posix()] = content
    for path, content in expected.items():
        result = _run_installer_git(
            repo,
            "show",
            f"HEAD:{path}",
            maximum=MAX_MANAGED_ARTIFACT_BYTES + 1,
        )
        if result.returncode != 0:
            raise InstallerError(f"installed artifact is not tracked at HEAD: {path}")
        if result.stdout != content:
            raise InstallerError(f"installed artifact differs from HEAD: {path}")


def _manifest_paths(manifest: Mapping[str, Any]) -> set[str]:
    return {_artifact_path(item["path"]).as_posix() for item in manifest["artifacts"]}


def _artifact_path(value: object) -> Path:
    if not isinstance(value, str) or not value:
        raise InstallerError("manifest artifact path must be a non-empty string")
    relative = Path(value)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or relative.as_posix() != value
        or not relative.parts
    ):
        raise InstallerError(f"unsafe manifest artifact path: {value}")
    return relative


def _repository_root(
    repo: Path, transaction: _InstallerTransaction | None = None,
    recovery_binding: tuple[Any, ...] | None = None,
) -> Path:
    try:
        requested = (
            require_verified_repo(repo, transaction=transaction)
            if recovery_binding is None
            else _require_verified_repo_for_recovery(repo, *recovery_binding)
        )
        result = _run_installer_git(
            requested,
            "rev-parse",
            "--show-toplevel",
            text=True,
            maximum=4096,
        )
    except (OSError, InstallerError) as exc:
        raise InstallerError(f"could not inspect repository path: {repo}") from exc
    if result.returncode != 0:
        raise InstallerError(f"not a Git repository: {requested}")
    root = Path(result.stdout.strip()).resolve()
    if root != requested:
        raise InstallerError(f"repository path must be its root: {requested}")
    return root


def _git_common_dir(repo: Path) -> Path:
    result = _run_installer_git(
        repo,
        "rev-parse",
        "--path-format=absolute",
        "--git-common-dir",
        text=True,
        maximum=4096,
    )
    if result.returncode != 0:
        raise InstallerError("could not locate trusted Git metadata directory")
    return Path(result.stdout.strip()).resolve()


def _git_dir(repo: Path) -> Path:
    result = _run_installer_git(
        repo,
        "rev-parse",
        "--path-format=absolute",
        "--absolute-git-dir",
        text=True,
        maximum=4096,
    )
    if result.returncode != 0:
        raise InstallerError("could not locate repository Git directory")
    return Path(result.stdout.strip()).resolve()


def _head_commit(repo: Path) -> str:
    result = _run_installer_git(
        repo,
        "rev-parse",
        "--verify",
        "HEAD^{commit}",
        text=True,
        maximum=4096,
    )
    if result.returncode != 0:
        raise InstallerError("could not inspect repository HEAD")
    return result.stdout.strip()


def _repository_precondition(repo: Path) -> RepositoryPrecondition:
    git_dir = _git_dir(repo)
    trusted_root = _git_common_dir(repo)
    candidates = {
        repo / ".git",
        git_dir,
        trusted_root,
        git_dir / "HEAD",
        git_dir / "commondir",
        git_dir / "config.worktree",
        trusted_root / "config",
    }
    paths = tuple(
        _capture_repository_path(path)
        for path in sorted(candidates, key=lambda item: str(item))
    )
    return RepositoryPrecondition(
        repo=repo,
        head=_head_commit(repo),
        status=_git_status(repo),
        git_dir=git_dir,
        trusted_root=trusted_root,
        paths=paths,
    )


def _receipt_path(repo: Path) -> Path:
    repository_id = _sha256(str(repo).encode())
    return Path("agentic-task/receipts") / f"{repository_id}.json"


def _require_clean_except(repo: Path, allowed: set[str]) -> None:
    entries = _porcelain_entries(_git_status(repo))
    conflicted = sorted(path for status, path in entries if "U" in status or status in {"AA", "DD"})
    if conflicted:
        raise InstallerError(f"working tree has unmerged changes: {', '.join(conflicted)}")
    unexpected = sorted({path for _, path in entries if path not in allowed})
    if unexpected:
        raise InstallerError(f"working tree has unmanaged changes: {', '.join(unexpected)}")


def _git_status(repo: Path) -> bytes:
    result = _run_installer_git(
        repo,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        maximum=MAX_INSTALLER_GIT_OUTPUT_BYTES,
    )
    if result.returncode != 0:
        raise InstallerError("could not inspect target Git status")
    return result.stdout


def _porcelain_entries(output: bytes) -> list[tuple[str, str]]:
    records = output.decode(errors="surrogateescape").split("\0")
    entries: list[tuple[str, str]] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        status = record[:2]
        entries.append((status, record[3:]))
        if "R" in status or "C" in status:
            if index < len(records) and records[index]:
                entries.append((status, records[index]))
                index += 1
    return entries


def _preflight_plan(plan: InstallPlan) -> None:
    if os.environ.get("AGENTIC_VERIFIED_REPO"):
        _repository_root(plan.repo)
        if (
            (plan.changes or plan.create_directories or plan.remove_directories)
            and not plan.repository_preconditions
        ):
            raise InstallerError("verified installer plan lacks repository preconditions")
    total_bytes = 0
    for change in plan.changes:
        for content in (change.before, change.after):
            if content is None:
                continue
            if len(content) > MAX_MANAGED_ARTIFACT_BYTES:
                raise InstallerError(
                    f"managed artifact exceeds {MAX_MANAGED_ARTIFACT_BYTES} bytes: "
                    f"{change.path}"
                )
            total_bytes += len(content)
    for precondition in plan.preconditions:
        if len(precondition.expected) > MAX_MANAGED_ARTIFACT_BYTES:
            raise InstallerError(
                f"managed artifact exceeds {MAX_MANAGED_ARTIFACT_BYTES} bytes: "
                f"{precondition.path}"
            )
        total_bytes += len(precondition.expected)
    if total_bytes > MAX_MANAGED_PLAN_BYTES:
        raise InstallerError(
            f"managed plan exceeds {MAX_MANAGED_PLAN_BYTES} bytes"
        )
    _preflight_repository_preconditions(plan)
    _preflight_preconditions(plan)
    for change in plan.changes:
        _preflight_change(plan, change)
    for directory in plan.create_directories:
        root = _root(plan, directory.scope)
        _inspect_managed_path(root, directory.path, expect_directory=True)
        if _path_exists(root / directory.path):
            raise InstallerError(f"directory changed after planning: {directory.path}")
    for directory in plan.remove_directories:
        root = _root(plan, directory.scope)
        _inspect_managed_path(root, directory.path, expect_directory=True)
        target = root / directory.path
        if not _path_exists(target) or not stat.S_ISDIR(target.lstat().st_mode):
            raise InstallerError(f"managed directory missing: {directory.path}")
        _require_directory_empty_after_plan(plan, directory)


def _preflight_repository_preconditions(
    plan: InstallPlan, *, exact_status: bool = True,
    transaction: _InstallerTransaction | None = None,
) -> None:
    _preflight_repository_core(plan, exact_status=exact_status, transaction=transaction)


def _preflight_recovery_preconditions(
    plan: InstallPlan, transaction: _InstallerTransaction | None,
    recovery: _InitRecovery | None, roots: dict[str, _BoundRoot],
    applied: _AppliedChange | _AppliedDirectory,
) -> None:
    binding = (recovery, plan, roots, applied) if recovery is not None else None
    _preflight_repository_core(
        plan, exact_status=False, transaction=transaction, recovery_binding=binding,
    )


def _preflight_repository_core(
    plan: InstallPlan, *, exact_status: bool = True,
    transaction: _InstallerTransaction | None = None,
    recovery_binding: tuple[Any, ...] | None = None,
) -> None:
    allowed = {
        change.path.as_posix()
        for change in plan.changes
        if change.scope == "repo"
    }
    allowed.update(
        precondition.path.as_posix()
        for precondition in plan.preconditions
        if precondition.scope == "repo"
    )
    for precondition in plan.repository_preconditions:
        if _repository_root(precondition.repo, transaction, recovery_binding) != precondition.repo:
            raise InstallerError("repository path changed after planning")
        if _git_dir(precondition.repo) != precondition.git_dir:
            raise InstallerError("repository Git directory changed after planning")
        if _git_common_dir(precondition.repo) != precondition.trusted_root:
            raise InstallerError("trusted Git metadata directory changed after planning")
        if _head_commit(precondition.repo) != precondition.head:
            raise InstallerError("repository HEAD changed after planning")
        for path in precondition.paths:
            observed = _capture_repository_path(path.path)
            if not _repository_path_matches(path, observed):
                raise InstallerError(
                    f"repository metadata changed after planning: {path.path}"
                )
        if exact_status:
            observed = _git_status(precondition.repo)
            if observed != precondition.status:
                planned_entries = set(_porcelain_entries(precondition.status))
                new_unmanaged = sorted(
                    {
                        path
                        for _, path in set(_porcelain_entries(observed)) - planned_entries
                        if path not in allowed
                    }
                )
                if new_unmanaged:
                    raise InstallerError(
                        "working tree has unmanaged changes: " + ", ".join(new_unmanaged)
                    )
                raise InstallerError("repository status changed after planning")
        else:
            _require_clean_except(precondition.repo, allowed)


def _preflight_preconditions(plan: InstallPlan) -> None:
    for precondition in plan.preconditions:
        content, metadata = _read_file(
            _root(plan, precondition.scope),
            precondition.path,
            enforce_repo_metadata=True,
        )
        if content != precondition.expected or metadata != precondition.metadata:
            raise InstallerError(
                f"unchanged managed artifact changed after planning: {precondition.path}"
            )


def _preflight_change(plan: InstallPlan, change: Change) -> None:
    root = _root(plan, change.scope)
    target = root / change.path
    if change.before is None:
        _inspect_managed_path(
            root,
            change.path,
            enforce_repo_metadata=True,
        )
        if _path_exists(target):
            raise InstallerError(f"target changed after planning: {change.path}")
        return
    actual, metadata = _read_file(
        root,
        change.path,
        enforce_repo_metadata=True,
    )
    if actual != change.before or metadata != change.before_metadata:
        raise InstallerError(f"target changed after planning: {change.path}")


def _require_directory_empty_after_plan(plan: InstallPlan, directory: DirectoryRef) -> None:
    root = _root(plan, directory.scope)
    actual = {entry.name for entry in (root / directory.path).iterdir()}
    removed_files = {
        change.path.name
        for change in plan.changes
        if change.scope == directory.scope
        and change.after is None
        and change.path.parent == directory.path
    }
    removed_directories = {
        item.path.name
        for item in plan.remove_directories
        if item.scope == directory.scope and item.path.parent == directory.path
    }
    unexpected = actual - removed_files - removed_directories
    if unexpected:
        names = ", ".join(sorted(unexpected))
        raise InstallerError(
            f"managed directory contains unmanaged entries: {directory.path}: {names}"
        )


def _removable_directories(
    root: Path,
    candidates: list[Path],
    changes: list[Change],
    *,
    scope: str = "repo",
) -> tuple[DirectoryRef, ...]:
    """Select installer-created directories that will be empty after file changes."""
    removable: set[Path] = set()
    ordered = sorted(
        candidates,
        key=lambda item: (len(item.parts), item.as_posix()),
        reverse=True,
    )
    removed_files = {
        change.path for change in changes if change.scope == scope and change.after is None
    }
    for relative in ordered:
        _inspect_managed_path(root, relative, expect_directory=True)
        target = root / relative
        if not _path_exists(target) or not stat.S_ISDIR(target.lstat().st_mode):
            raise InstallerError(f"managed directory missing: {relative}")
        actual = {entry.name for entry in target.iterdir()}
        removed_names = {path.name for path in removed_files if path.parent == relative} | {
            path.name for path in removable if path.parent == relative
        }
        if not actual - removed_names:
            removable.add(relative)
    return tuple(DirectoryRef(path, scope) for path in ordered if path in removable)


def _missing_parent_directories(
    root: Path,
    paths: Iterable[Path],
    *,
    enforce_repo_metadata: bool = True,
) -> list[Path]:
    missing: set[Path] = set()
    for path in paths:
        _inspect_managed_path(
            root,
            path,
            enforce_repo_metadata=enforce_repo_metadata,
        )
        parent = path.parent
        while parent != Path("."):
            target = root / parent
            if _path_exists(target):
                break
            missing.add(parent)
            parent = parent.parent
    return sorted(missing, key=lambda item: (len(item.parts), item.as_posix()))


def _inspect_managed_path(
    root: Path,
    relative: Path,
    *,
    expect_directory: bool = False,
    enforce_repo_metadata: bool = True,
) -> None:
    current = root
    for part in relative.parent.parts:
        current = current / part
        if not _path_exists(current):
            continue
        try:
            metadata = current.lstat()
        except OSError as exc:
            raise InstallerError(f"could not inspect managed path: {current}") from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise InstallerError(f"managed parent must be a real directory: {current}")
    target = root / relative
    if not _path_exists(target):
        return
    try:
        metadata = target.lstat()
    except OSError as exc:
        raise InstallerError(f"could not inspect managed path: {target}") from exc
    if expect_directory:
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise InstallerError(f"managed directory must not be aliased: {target}")
        return
    _validate_file_metadata(target, metadata, enforce_repo_metadata)


def _validate_file_metadata(
    target: Path, metadata: os.stat_result, enforce_repo_metadata: bool
) -> None:
    if stat.S_ISLNK(metadata.st_mode):
        raise InstallerError(f"managed artifact must not be a symlink: {target}")
    if not stat.S_ISREG(metadata.st_mode):
        raise InstallerError(f"managed artifact must be a regular file: {target}")
    if metadata.st_nlink != 1:
        raise InstallerError(f"managed artifact must not be hard-linked: {target}")
    if enforce_repo_metadata and metadata.st_uid != os.getuid():
        raise InstallerError(f"managed artifact must be owned by the current user: {target}")
    flags = getattr(metadata, "st_flags", 0)
    if flags:
        raise InstallerError(f"managed artifact has unsupported filesystem flags: {target}")
    attribute_names = _list_extended_attributes(target)
    known_acl_attributes = {
        "com.apple.acl.text",
        "system.posix_acl_access",
        "system.posix_acl_default",
    }
    if known_acl_attributes.intersection(attribute_names):
        raise InstallerError(f"managed artifact has unsupported access controls: {target}")
    _reject_access_control_list(target)


def _list_extended_attributes(target: Path) -> list[str]:
    listxattr = getattr(os, "listxattr", None)
    if listxattr is not None:
        try:
            return sorted(
                name
                for name in listxattr(target, follow_symlinks=False)
                if name not in _OS_MANAGED_XATTRS
            )
        except OSError as exc:
            if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                return []
            raise InstallerError(f"could not inspect extended attributes: {target}") from exc
    xattr = shutil.which("xattr")
    if xattr is None:  # pragma: no cover - platform-specific fail-closed path
        raise InstallerError("platform cannot inspect extended attributes safely")
    try:
        result = subprocess.run([xattr, str(target)], capture_output=True, text=True, check=False)
    except OSError as exc:  # pragma: no cover - platform-specific failure
        raise InstallerError(f"could not inspect extended attributes: {target}") from exc
    if result.returncode != 0:
        raise InstallerError(f"could not inspect extended attributes: {target}")
    return sorted(
        line
        for line in result.stdout.splitlines()
        if line and line not in _OS_MANAGED_XATTRS
    )


def _read_extended_attributes(target: Path) -> tuple[tuple[str, bytes], ...]:
    result: list[tuple[str, bytes]] = []
    getxattr = getattr(os, "getxattr", None)
    xattr = shutil.which("xattr")
    for name in _list_extended_attributes(target):
        try:
            if getxattr is not None:
                value = getxattr(target, name, follow_symlinks=False)
            elif xattr is not None:
                completed = subprocess.run(
                    [xattr, "-px", name, str(target)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if completed.returncode != 0:
                    raise OSError(completed.stderr.strip())
                value = bytes.fromhex(completed.stdout)
            else:  # pragma: no cover - guarded by _list_extended_attributes
                raise OSError("xattr reader unavailable")
        except (OSError, ValueError) as exc:
            raise InstallerError(f"could not read extended attributes: {target}") from exc
        result.append((name, value))
    return tuple(result)


def _write_extended_attributes(target: Path, attributes: tuple[tuple[str, bytes], ...]) -> None:
    setxattr = getattr(os, "setxattr", None)
    removexattr = getattr(os, "removexattr", None)
    xattr = shutil.which("xattr")
    for name in _list_extended_attributes(target):
        try:
            if removexattr is not None:
                removexattr(target, name, follow_symlinks=False)
            elif xattr is not None:
                completed = subprocess.run(
                    [xattr, "-d", name, str(target)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if completed.returncode != 0:
                    raise OSError(completed.stderr.strip())
            else:  # pragma: no cover - platform-specific fail-closed path
                raise OSError("xattr remover unavailable")
        except OSError as exc:
            raise InstallerError(f"could not reset extended attributes: {target}") from exc
    for name, value in attributes:
        try:
            if setxattr is not None:
                setxattr(target, name, value, follow_symlinks=False)
            elif xattr is not None:
                completed = subprocess.run(
                    [xattr, "-wx", name, value.hex(), str(target)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if completed.returncode != 0:
                    raise OSError(completed.stderr.strip())
            else:  # pragma: no cover - platform-specific fail-closed path
                raise OSError("xattr writer unavailable")
        except OSError as exc:
            raise InstallerError(f"could not preserve extended attributes: {target}") from exc


def _reject_access_control_list(target: Path) -> None:
    if sys.platform != "darwin":
        return
    try:
        result = subprocess.run(
            ["/bin/ls", "-lde", str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:  # pragma: no cover - system utility missing
        raise InstallerError(f"could not inspect access controls: {target}") from exc
    if result.returncode != 0:
        raise InstallerError(f"could not inspect access controls: {target}")
    mode_token = result.stdout.split(maxsplit=1)[0]
    if mode_token.endswith("+"):
        raise InstallerError(f"managed artifact has unsupported access controls: {target}")


def _read_file(
    root: Path,
    relative: Path,
    *,
    enforce_repo_metadata: bool = True,
) -> tuple[bytes, FileMetadata]:
    parts = _safe_relative_path(relative)
    target = root / relative
    directory_flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
    )
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    parent = descriptor = -1
    current = root
    try:
        parent, _ = _walk_absolute_directory(root)
        for component in parts[:-1]:
            before = os.stat(component, dir_fd=parent, follow_symlinks=False)
            child = os.open(component, directory_flags, dir_fd=parent)
            current /= component
            opened_parent = _validate_directory_descriptor(child, current)
            if (before.st_dev, before.st_ino) != (
                opened_parent.device,
                opened_parent.inode,
            ):
                os.close(child)
                raise InstallerError(
                    f"managed parent changed while reading: {relative}"
                )
            os.close(parent)
            parent = child
        before = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if stat.S_ISLNK(before.st_mode):
            raise InstallerError(f"managed artifact must not be a symlink: {target}")
        if not stat.S_ISREG(before.st_mode):
            raise InstallerError(f"managed artifact must be a regular file: {target}")
        descriptor = os.open(parts[-1], file_flags, dir_fd=parent)
        metadata, attributes = _validate_file_descriptor(
            descriptor,
            target,
            enforce_repo_metadata=enforce_repo_metadata,
        )
        if (before.st_dev, before.st_ino) != (metadata.st_dev, metadata.st_ino):
            raise InstallerError(f"managed artifact changed while reading: {relative}")
        if metadata.st_size > MAX_MANAGED_ARTIFACT_BYTES:
            raise InstallerError(
                f"managed artifact exceeds {MAX_MANAGED_ARTIFACT_BYTES} bytes: "
                f"{relative}"
            )
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            content = stream.read(MAX_MANAGED_ARTIFACT_BYTES + 1)
        after = os.fstat(descriptor)
        if _filesystem_marker(after) != _filesystem_marker(metadata):
            raise InstallerError(f"managed artifact changed while reading: {relative}")
    except InstallerError:
        raise
    except OSError as exc:
        raise InstallerError(f"could not read managed artifact: {target}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if parent >= 0:
            os.close(parent)
    if len(content) > MAX_MANAGED_ARTIFACT_BYTES or len(content) != metadata.st_size:
        raise InstallerError(f"managed artifact changed while reading: {relative}")
    return content, FileMetadata(
        stat.S_IMODE(metadata.st_mode),
        metadata.st_uid,
        metadata.st_gid,
        metadata.st_atime_ns,
        metadata.st_mtime_ns,
        attributes,
    )


def _filesystem_marker(metadata: os.stat_result) -> _FilesystemMarker:
    return _FilesystemMarker(
        metadata.st_dev,
        metadata.st_ino,
        stat.S_IMODE(metadata.st_mode),
        metadata.st_uid,
        metadata.st_gid,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _validate_directory_descriptor(
    descriptor: int,
    display: Path,
    *,
    allow_root_owner: bool = False,
) -> _FilesystemMarker:
    metadata = os.fstat(descriptor)
    allowed_owners = {os.geteuid(), 0} if allow_root_owner else {os.geteuid()}
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid not in allowed_owners
        or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        raise InstallerError(f"unsafe managed directory: {display}")
    try:
        _reject_fd_access_controls(descriptor, display)
    except VerifiedContextError as exc:
        raise InstallerError(f"unsafe managed directory: {display}") from exc
    return _filesystem_marker(metadata)


def _validate_file_descriptor(
    descriptor: int,
    display: Path,
    *,
    enforce_repo_metadata: bool = True,
) -> tuple[os.stat_result, tuple[tuple[str, bytes], ...]]:
    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode):
        raise InstallerError(f"managed artifact must be a regular file: {display}")
    if metadata.st_nlink != 1:
        raise InstallerError(f"managed artifact must not be hard-linked: {display}")
    if enforce_repo_metadata and metadata.st_uid != os.geteuid():
        raise InstallerError(f"managed artifact must be owned by the current user: {display}")
    if getattr(metadata, "st_flags", 0):
        raise InstallerError(f"managed artifact has unsupported filesystem flags: {display}")
    try:
        _reject_fd_access_controls(descriptor, display)
    except VerifiedContextError as exc:
        raise InstallerError(f"managed artifact has unsupported access controls: {display}") from exc
    attributes = _read_extended_attributes_fd(descriptor, display)
    return metadata, attributes


class _DarwinXattr:
    """Descriptor xattr calls through libSystem, for macOS CPython.

    CPython exposes os.listxattr and friends only on Linux. On macOS the
    installer used to run /usr/bin/xattr on /dev/fd/N with the descriptor in
    pass_fds. Under load the child intermittently got EBADF for /dev/fd/N while
    the parent's descriptor was still open on the same inode (task 0089: 8 of
    360 stressed runs). Calling flistxattr/fgetxattr/fsetxattr/fremovexattr on
    the descriptor itself needs no child process and no /dev/fd lookup.
    """

    _MAX_BYTES = 16 * 1024 * 1024

    def __init__(self) -> None:
        import ctypes

        self._ctypes = ctypes
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        self._flistxattr = libc.flistxattr
        self._flistxattr.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
        self._flistxattr.restype = ctypes.c_ssize_t
        self._fgetxattr = libc.fgetxattr
        self._fgetxattr.argtypes = [
            ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
            ctypes.c_uint32, ctypes.c_int,
        ]
        self._fgetxattr.restype = ctypes.c_ssize_t
        self._fsetxattr = libc.fsetxattr
        self._fsetxattr.argtypes = [
            ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
            ctypes.c_uint32, ctypes.c_int,
        ]
        self._fsetxattr.restype = ctypes.c_int
        self._fremovexattr = libc.fremovexattr
        self._fremovexattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        self._fremovexattr.restype = ctypes.c_int

    def _error(self) -> OSError:
        number = self._ctypes.get_errno()
        return OSError(number, os.strerror(number))

    def _sized(self, call: Callable[[Any, int], int]) -> bytes:
        # Size, allocate, read; retry if the data grew in between (ERANGE).
        for _ in range(3):
            size = call(None, 0)
            if size < 0:
                raise self._error()
            if size > self._MAX_BYTES:
                raise OSError(errno.EFBIG, "extended attribute data is too large")
            if size == 0:
                # A zero-size buffer makes the second call another size query:
                # never read into it, or a value that grew meanwhile would
                # come back as an invented NUL byte.
                return b""
            buffer = self._ctypes.create_string_buffer(size)
            read = call(buffer, size)
            if read >= 0:
                return buffer.raw[:read]
            if self._ctypes.get_errno() != errno.ERANGE:
                raise self._error()
        raise OSError(errno.ERANGE, "extended attributes kept changing while read")

    def listxattr(self, descriptor: int) -> list[str]:
        raw = self._sized(lambda buffer, size: self._flistxattr(descriptor, buffer, size, 0))
        return [os.fsdecode(name) for name in raw.split(b"\0") if name]

    def getxattr(self, descriptor: int, name: str) -> bytes:
        encoded = os.fsencode(name)
        return self._sized(
            lambda buffer, size: self._fgetxattr(descriptor, encoded, buffer, size, 0, 0)
        )

    def setxattr(self, descriptor: int, name: str, value: bytes) -> None:
        if self._fsetxattr(descriptor, os.fsencode(name), value, len(value), 0, 0) != 0:
            raise self._error()

    def removexattr(self, descriptor: int, name: str) -> None:
        if self._fremovexattr(descriptor, os.fsencode(name), 0) != 0:
            raise self._error()


_DARWIN_XATTR: _DarwinXattr | None = None


def _native_xattr(name: str) -> Callable[..., Any] | None:
    """os.<name> where CPython has it (Linux), libSystem on macOS, else None.

    None leaves only the /usr/bin/xattr fallback, kept for other platforms.
    """
    function = getattr(os, name, None)
    if function is not None:
        return function
    if sys.platform != "darwin":
        return None
    global _DARWIN_XATTR
    if _DARWIN_XATTR is None:
        _DARWIN_XATTR = _DarwinXattr()
    return getattr(_DARWIN_XATTR, name)


def _run_xattr_fd(arguments: list[str], descriptor: int, display: Path) -> subprocess.CompletedProcess[str]:
    xattr = shutil.which("xattr")
    if xattr is None:
        raise InstallerError("platform cannot inspect extended attributes safely")
    try:
        return subprocess.run(
            [xattr, *arguments, f"/dev/fd/{descriptor}"],
            capture_output=True,
            text=True,
            check=False,
            pass_fds=(descriptor,),
        )
    except OSError as exc:
        raise InstallerError(f"could not inspect extended attributes: {display}") from exc


def _xattr_failure(result: subprocess.CompletedProcess[str]) -> str:
    """The xattr child's exit status and bounded stderr, for a raised error."""
    detail = " ".join(result.stderr.split())[-500:]
    return f"xattr exited {result.returncode}" + (f": {detail}" if detail else "")


def _list_extended_attributes_fd(descriptor: int, display: Path) -> list[str]:
    listxattr = _native_xattr("listxattr")
    if listxattr is not None:
        try:
            return sorted(
                name
                for name in listxattr(descriptor)
                if name not in _OS_MANAGED_XATTRS
            )
        except (OSError, TypeError) as exc:
            if isinstance(exc, OSError) and exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                return []
            raise InstallerError(f"could not inspect extended attributes: {display}: {exc}") from exc
    result = _run_xattr_fd([], descriptor, display)
    if result.returncode != 0:
        raise InstallerError(
            f"could not inspect extended attributes: {display}: {_xattr_failure(result)}"
        )
    return sorted(
        line
        for line in result.stdout.splitlines()
        if line and line not in _OS_MANAGED_XATTRS
    )


def _read_extended_attributes_fd(
    descriptor: int, display: Path
) -> tuple[tuple[str, bytes], ...]:
    getxattr = _native_xattr("getxattr")
    result: list[tuple[str, bytes]] = []
    for name in _list_extended_attributes_fd(descriptor, display):
        try:
            if getxattr is not None:
                value = getxattr(descriptor, name)
            else:
                completed = _run_xattr_fd(["-px", name], descriptor, display)
                if completed.returncode != 0:
                    raise OSError(_xattr_failure(completed))
                value = bytes.fromhex(completed.stdout)
        except (OSError, TypeError, ValueError) as exc:
            raise InstallerError(f"could not read extended attributes: {display}: {exc}") from exc
        result.append((name, value))
    return tuple(result)


def _write_extended_attributes_fd(
    descriptor: int,
    display: Path,
    attributes: tuple[tuple[str, bytes], ...],
) -> None:
    setxattr = _native_xattr("setxattr")
    removexattr = _native_xattr("removexattr")
    for name in _list_extended_attributes_fd(descriptor, display):
        try:
            if removexattr is not None:
                removexattr(descriptor, name)
            else:
                completed = _run_xattr_fd(["-d", name], descriptor, display)
                if completed.returncode != 0:
                    raise OSError(_xattr_failure(completed))
        except (OSError, TypeError) as exc:
            raise InstallerError(f"could not reset extended attributes: {display}: {exc}") from exc
    for name, value in attributes:
        try:
            if setxattr is not None:
                setxattr(descriptor, name, value)
            else:
                completed = _run_xattr_fd(["-wx", name, value.hex()], descriptor, display)
                if completed.returncode != 0:
                    raise OSError(_xattr_failure(completed))
        except (OSError, TypeError) as exc:
            raise InstallerError(f"could not preserve extended attributes: {display}: {exc}") from exc


def _capture_repository_path(path: Path) -> RepositoryPathPrecondition:
    parent = -1
    descriptor = -1
    try:
        parent, _ = _walk_absolute_directory(path.parent)
        before = _stat_at(parent, path.name)
        if before is None:
            return RepositoryPathPrecondition(path, "absent", None, None, None)
        if stat.S_ISDIR(before.st_mode):
            descriptor = os.open(
                path.name,
                os.O_RDONLY
                | os.O_DIRECTORY
                | os.O_NOFOLLOW
                | getattr(os, "O_CLOEXEC", 0),
                dir_fd=parent,
            )
            marker = _validate_directory_descriptor(descriptor, path)
            if (before.st_dev, before.st_ino) != (marker.device, marker.inode):
                raise InstallerError(f"repository path changed while planning: {path}")
            return RepositoryPathPrecondition(path, "directory", None, None, marker)
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent,
        )
        opened, xattrs = _validate_file_descriptor(
            descriptor, path, enforce_repo_metadata=False
        )
        if (
            opened.st_uid not in {0, os.geteuid()}
            or stat.S_IMODE(opened.st_mode) & 0o022
            or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise InstallerError(f"unsafe repository metadata path: {path}")
        chunks: list[bytes] = []
        total = 0
        while chunk := os.read(descriptor, 65536):
            chunks.append(chunk)
            total += len(chunk)
            if total > 1024 * 1024:
                raise InstallerError(f"repository metadata path is too large: {path}")
        after = os.fstat(descriptor)
        if _filesystem_marker(opened) != _filesystem_marker(after):
            raise InstallerError(f"repository path changed while planning: {path}")
        metadata = FileMetadata(
            stat.S_IMODE(opened.st_mode),
            opened.st_uid,
            opened.st_gid,
            opened.st_atime_ns,
            opened.st_mtime_ns,
            xattrs,
        )
        return RepositoryPathPrecondition(
            path,
            "file",
            b"".join(chunks),
            metadata,
            _filesystem_marker(opened),
        )
    except OSError as exc:
        raise InstallerError(f"could not inspect repository metadata path: {path}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if parent >= 0:
            os.close(parent)


def _repository_path_matches(
    expected: RepositoryPathPrecondition,
    observed: RepositoryPathPrecondition,
) -> bool:
    if (expected.path, expected.kind) != (observed.path, observed.kind):
        return False
    if expected.kind == "directory":
        assert expected.marker is not None and observed.marker is not None
        return _same_directory_binding(expected.marker, observed.marker)
    return expected == observed


def _walk_absolute_directory(path: Path) -> tuple[int, _FilesystemMarker]:
    if (
        not path.is_absolute()
        or path != Path(os.path.normpath(path))
        or not hasattr(os, "O_NOFOLLOW")
    ):
        raise InstallerError(f"managed root is not a canonical POSIX path: {path}")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = -1
    current = Path("/")
    try:
        descriptor = os.open("/", flags)
        marker = _validate_directory_descriptor(
            descriptor, current, allow_root_owner=True
        )
        components = path.parts[1:]
        for index, component in enumerate(components):
            before = os.stat(component, dir_fd=descriptor, follow_symlinks=False)
            child = os.open(component, flags, dir_fd=descriptor)
            current /= component
            opened = _validate_directory_descriptor(
                child,
                current,
                allow_root_owner=index < len(components) - 1,
            )
            if (before.st_dev, before.st_ino) != (opened.device, opened.inode):
                os.close(child)
                raise InstallerError(f"managed root changed while binding: {path}")
            os.close(descriptor)
            descriptor = child
            marker = opened
        return descriptor, marker
    except OSError as exc:
        if descriptor >= 0:
            os.close(descriptor)
        raise InstallerError(f"could not bind managed root: {path}") from exc
    except Exception:
        if descriptor >= 0:
            os.close(descriptor)
        raise


def _bind_mutation_root(path: Path) -> _BoundRoot:
    descriptor, marker = _walk_absolute_directory(path)
    return _BoundRoot(path, descriptor, marker, {Path("."): marker})


def _bind_mutation_roots(plan: InstallPlan) -> dict[str, _BoundRoot]:
    roots: dict[str, _BoundRoot] = {}
    try:
        roots["repo"] = _bind_mutation_root(plan.repo)
        roots["trusted"] = _bind_mutation_root(plan.trusted_root)
        relevant: dict[str, set[Path]] = {"repo": set(), "trusted": set()}
        for change in plan.changes:
            relevant[change.scope].add(change.path.parent)
        for directory in (*plan.create_directories, *plan.remove_directories):
            relevant[directory.scope].add(directory.path)
            relevant[directory.scope].add(directory.path.parent)
        for scope, paths in relevant.items():
            for relative in sorted(
                paths,
                key=lambda item: (len(item.parts), item.as_posix()),
            ):
                _bind_existing_directory(roots[scope], relative)
        return roots
    except Exception:
        _close_mutation_roots(roots)
        raise


def _close_mutation_roots(roots: Mapping[str, _BoundRoot]) -> None:
    for bound in roots.values():
        try:
            os.close(bound.descriptor)
        except OSError:
            pass


def _assert_bound_root(root: _BoundRoot) -> None:
    rebound = -1
    try:
        opened = _validate_directory_descriptor(root.descriptor, root.path)
        rebound, current = _walk_absolute_directory(root.path)
    except (OSError, InstallerError) as exc:
        raise InstallerError(f"managed root changed during apply: {root.path}") from exc
    finally:
        if rebound >= 0:
            os.close(rebound)
    stable = ("device", "inode", "mode", "uid", "gid")
    if any(
        getattr(opened, field) != getattr(root.marker, field)
        or getattr(current, field) != getattr(root.marker, field)
        for field in stable
    ):
        raise InstallerError(f"managed root changed during apply: {root.path}")


def _safe_relative_path(relative: Path) -> tuple[str, ...]:
    if relative.is_absolute() or not relative.parts or any(
        part in {"", ".", ".."} for part in relative.parts
    ):
        raise InstallerError(f"managed path is not canonical: {relative}")
    return relative.parts


def _same_directory_binding(
    left: _FilesystemMarker, right: _FilesystemMarker
) -> bool:
    fields = ("device", "inode", "mode", "uid", "gid")
    return all(getattr(left, field) == getattr(right, field) for field in fields)


def _bind_existing_directory(root: _BoundRoot, relative: Path) -> None:
    if relative == Path("."):
        return
    parts = _safe_relative_path(relative)
    descriptor = os.dup(root.descriptor)
    current = root.path
    current_relative = Path(".")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        for component in parts:
            before = _stat_at(descriptor, component)
            if before is None:
                return
            current /= component
            current_relative /= component
            child = os.open(component, flags, dir_fd=descriptor)
            opened = _validate_directory_descriptor(child, current)
            if (before.st_dev, before.st_ino) != (opened.device, opened.inode):
                os.close(child)
                raise InstallerError(f"managed parent changed while binding: {current}")
            expected = root.directories.get(current_relative)
            if expected is not None and not _same_directory_binding(expected, opened):
                os.close(child)
                raise InstallerError(f"managed parent changed while binding: {current}")
            root.directories[current_relative] = opened
            os.close(descriptor)
            descriptor = child
    except OSError as exc:
        raise InstallerError(f"could not bind managed parent: {current}") from exc
    finally:
        os.close(descriptor)


def _open_parent_at(root: _BoundRoot, relative: Path) -> tuple[int, str]:
    parts = _safe_relative_path(relative)
    _assert_bound_root(root)
    descriptor = os.dup(root.descriptor)
    current = root.path
    current_relative = Path(".")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        for component in parts[:-1]:
            current /= component
            current_relative /= component
            before = os.stat(component, dir_fd=descriptor, follow_symlinks=False)
            child = os.open(component, flags, dir_fd=descriptor)
            opened = _validate_directory_descriptor(child, current)
            if (before.st_dev, before.st_ino) != (opened.device, opened.inode):
                os.close(child)
                raise InstallerError(f"managed parent changed during apply: {current}")
            expected = root.directories.get(current_relative)
            if expected is None or not _same_directory_binding(expected, opened):
                os.close(child)
                raise InstallerError(f"managed parent changed during apply: {current}")
            os.close(descriptor)
            descriptor = child
        return descriptor, parts[-1]
    except OSError as exc:
        os.close(descriptor)
        raise InstallerError(f"could not bind managed parent: {current}") from exc
    except Exception:
        os.close(descriptor)
        raise


def _stat_at(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _preflight_expected_at(
    root: _BoundRoot,
    relative: Path,
    expected_content: bytes | None,
    expected_metadata: FileMetadata | None,
) -> _FilesystemMarker | None:
    parent, name = _open_parent_at(root, relative)
    display = root.path / relative
    descriptor = -1
    try:
        before = _stat_at(parent, name)
        if expected_content is None:
            if before is not None:
                raise InstallerError(f"target changed after planning: {relative}")
            return None
        if before is None or expected_metadata is None:
            raise InstallerError(f"target changed after planning: {relative}")
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent,
        )
        opened, xattrs = _validate_file_descriptor(descriptor, display)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise InstallerError(f"target changed after planning: {relative}")
        if (
            opened.st_size > MAX_MANAGED_ARTIFACT_BYTES
            or len(expected_content) > MAX_MANAGED_ARTIFACT_BYTES
            or opened.st_size != len(expected_content)
        ):
            raise InstallerError(f"target changed after planning: {relative}")
        offset = 0
        while chunk := os.read(descriptor, 1024 * 1024):
            end = offset + len(chunk)
            if end > len(expected_content) or chunk != expected_content[offset:end]:
                raise InstallerError(f"target changed after planning: {relative}")
            offset = end
        after = os.fstat(descriptor)
        if _filesystem_marker(after) != _filesystem_marker(opened):
            raise InstallerError(f"target changed after planning: {relative}")
        actual_metadata = FileMetadata(
            stat.S_IMODE(opened.st_mode),
            opened.st_uid,
            opened.st_gid,
            opened.st_atime_ns,
            opened.st_mtime_ns,
            xattrs,
        )
        if offset != len(expected_content) or not _metadata_matches(
            actual_metadata, expected_metadata
        ):
            raise InstallerError(f"target changed after planning: {relative}")
        return _filesystem_marker(opened)
    except OSError as exc:
        raise InstallerError(f"could not inspect managed artifact: {display}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent)


def _preflight_change_at(root: _BoundRoot, change: Change) -> _FilesystemMarker | None:
    return _preflight_expected_at(
        root,
        change.path,
        change.before,
        change.before_metadata,
    )


def _metadata_matches(actual: FileMetadata, expected: FileMetadata) -> bool:
    return (
        actual.mode == expected.mode
        and actual.uid == expected.uid
        and actual.gid == expected.gid
        and actual.xattrs == expected.xattrs
        and (expected.mtime_ns is None or actual.mtime_ns == expected.mtime_ns)
    )


def _preflight_directory_at(
    root: _BoundRoot,
    relative: Path,
    *,
    must_exist: bool,
) -> _FilesystemMarker | None:
    parent, name = _open_parent_at(root, relative)
    descriptor = -1
    display = root.path / relative
    try:
        before = _stat_at(parent, name)
        if before is None:
            if must_exist:
                raise InstallerError(f"managed directory missing: {relative}")
            return None
        if not must_exist:
            raise InstallerError(f"directory changed after planning: {relative}")
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent,
        )
        marker = _validate_directory_descriptor(descriptor, display)
        if (before.st_dev, before.st_ino) != (marker.device, marker.inode):
            raise InstallerError(f"managed directory changed during apply: {relative}")
        bound = root.directories.get(relative)
        if bound is None or not _same_directory_binding(bound, marker):
            raise InstallerError(f"managed directory changed during apply: {relative}")
        if os.listdir(descriptor):
            raise InstallerError(f"managed directory is not empty: {relative}")
        return marker
    except OSError as exc:
        raise InstallerError(f"could not inspect managed directory: {relative}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent)


def _open_bound_directory_at(root: _BoundRoot, relative: Path) -> int:
    parent, name = _open_parent_at(root, relative)
    descriptor = -1
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        marker = _validate_directory_descriptor(descriptor, root.path / relative)
        expected = root.directories.get(relative)
        if expected is None or not _same_directory_binding(expected, marker):
            raise InstallerError(f"managed directory changed during apply: {relative}")
        _recheck_target_at(parent, name, marker, root.path / relative)
        return descriptor
    except Exception:
        if descriptor >= 0:
            os.close(descriptor)
        raise
    finally:
        os.close(parent)


def _directory_metadata_at(root: _BoundRoot, relative: Path) -> FileMetadata:
    descriptor = _open_bound_directory_at(root, relative)
    try:
        marker = os.fstat(descriptor)
        return FileMetadata(
            stat.S_IMODE(marker.st_mode), marker.st_uid, marker.st_gid,
            marker.st_atime_ns, marker.st_mtime_ns,
            _read_extended_attributes_fd(descriptor, root.path / relative),
        )
    finally:
        os.close(descriptor)


def _restore_directory_metadata_at(
    root: _BoundRoot, relative: Path, metadata: FileMetadata
) -> None:
    descriptor = _open_bound_directory_at(root, relative)
    try:
        current = _directory_metadata_at(root, relative)
        if (current.mode, current.uid, current.gid, current.xattrs) != (
            metadata.mode, metadata.uid, metadata.gid, metadata.xattrs
        ):
            raise InstallerError(f"directory metadata changed before rollback: {relative}")
        if metadata.atime_ns is not None and metadata.mtime_ns is not None:
            os.utime(descriptor, ns=(metadata.atime_ns, metadata.mtime_ns))
        _fsync_directory_fd(descriptor)
    finally:
        os.close(descriptor)


def _create_directory_at(
    root: _BoundRoot, relative: Path, *, metadata: FileMetadata | None = None
) -> _FilesystemMarker:
    parent, name = _open_parent_at(root, relative)
    descriptor = -1
    mutated = False
    marker: _FilesystemMarker | None = None
    try:
        if _stat_at(parent, name) is not None:
            raise InstallerError(f"directory changed after planning: {relative}")
        os.mkdir(name, mode=metadata.mode if metadata is not None else 0o755, dir_fd=parent)
        mutated = True
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent,
        )
        marker = _filesystem_marker(os.fstat(descriptor))
        root.directories[relative] = marker
        if metadata is not None:
            os.fchown(descriptor, metadata.uid, metadata.gid)
            os.fchmod(descriptor, metadata.mode)
            _write_extended_attributes_fd(descriptor, root.path / relative, metadata.xattrs)
            if metadata.atime_ns is not None and metadata.mtime_ns is not None:
                os.utime(descriptor, ns=(metadata.atime_ns, metadata.mtime_ns))
        marker = _validate_directory_descriptor(descriptor, root.path / relative)
        root.directories[relative] = marker
        _recheck_target_at(parent, name, marker, root.path / relative)
        _fsync_directory_fd(parent)
        return marker
    except (OSError, InstallerError) as exc:
        error = InstallerError(f"could not create managed directory: {relative}")
        if mutated:
            raise _MutationAppliedError(str(error), marker) from exc
        raise error from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent)


def _remove_directory_at(
    root: _BoundRoot,
    relative: Path,
    *,
    expected: _FilesystemMarker | None,
) -> None:
    if expected is None:
        raise InstallerError(f"missing directory binding: {relative}")
    parent, name = _open_parent_at(root, relative)
    descriptor = -1
    mutated = False
    try:
        before = _stat_at(parent, name)
        if before is None or _filesystem_marker(before) != expected:
            raise InstallerError(f"managed directory changed during apply: {relative}")
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent,
        )
        opened = _validate_directory_descriptor(descriptor, root.path / relative)
        if opened != expected or os.listdir(descriptor):
            raise InstallerError(f"managed directory changed during apply: {relative}")
        os.close(descriptor)
        descriptor = -1
        current = _stat_at(parent, name)
        if current is None or _filesystem_marker(current) != expected:
            raise InstallerError(f"managed directory changed during apply: {relative}")
        os.rmdir(name, dir_fd=parent)
        mutated = True
        root.directories.pop(relative, None)
        _fsync_directory_fd(parent)
    except (OSError, InstallerError) as exc:
        error = InstallerError(f"could not remove managed directory: {relative}")
        if mutated:
            raise _MutationAppliedError(str(error)) from exc
        raise error from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent)


def _recheck_target_at(
    parent: int,
    name: str,
    expected: _FilesystemMarker | None,
    display: Path,
) -> None:
    current = _stat_at(parent, name)
    if expected is None:
        if current is not None:
            raise InstallerError(f"target changed after planning: {display}")
        return
    if current is None or _filesystem_marker(current) != expected:
        raise InstallerError(f"target changed after planning: {display}")


def _replace_at(
    root: _BoundRoot,
    relative: Path,
    content: bytes | None,
    metadata: FileMetadata | None,
    *,
    expected: _FilesystemMarker | None,
    create_only: bool = False,
) -> _FilesystemMarker | None:
    parent, name = _open_parent_at(root, relative)
    display = root.path / relative
    temporary: str | None = None
    descriptor = -1
    mutated = False
    result_marker: _FilesystemMarker | None = None
    try:
        _recheck_target_at(parent, name, expected, display)
        if content is None:
            if expected is None:
                return None
            os.unlink(name, dir_fd=parent)
            mutated = True
            _fsync_directory_fd(parent)
            return None
        if metadata is None:
            raise InstallerError(f"missing metadata for managed artifact: {display}")
        for _ in range(128):
            candidate = f".{name}.{secrets.token_hex(12)}"
            try:
                descriptor = os.open(
                    candidate,
                    os.O_RDWR
                    | os.O_CREAT
                    | os.O_EXCL
                    | os.O_NOFOLLOW
                    | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                    dir_fd=parent,
                )
            except FileExistsError:
                continue
            temporary = candidate
            break
        if temporary is None or descriptor < 0:
            raise InstallerError(f"could not allocate managed temporary: {display}")
        os.fchmod(descriptor, metadata.mode)
        os.fchown(descriptor, metadata.uid, metadata.gid)
        remaining = memoryview(content)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError("short managed artifact write")
            remaining = remaining[written:]
        if metadata.atime_ns is not None and metadata.mtime_ns is not None:
            os.utime(descriptor, ns=(metadata.atime_ns, metadata.mtime_ns))
        _write_extended_attributes_fd(descriptor, display, metadata.xattrs)
        os.fsync(descriptor)
        _recheck_target_at(parent, name, expected, display)
        if create_only:
            if expected is not None:
                raise InstallerError(f"create-only target already existed: {display}")
            try:
                os.link(
                    temporary,
                    name,
                    src_dir_fd=parent,
                    dst_dir_fd=parent,
                    follow_symlinks=False,
                )
            except FileExistsError as exc:
                # A concurrent writer owns the destination now; preserve it.
                raise InstallerError(f"target changed after planning: {display}") from exc
            mutated = True
            result_marker = _filesystem_marker(os.fstat(descriptor))
            os.unlink(temporary, dir_fd=parent)
            temporary = None
            result_marker = _filesystem_marker(os.fstat(descriptor))
        else:
            if expected is None:
                raise InstallerError(f"replacement target disappeared: {display}")
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            mutated = True
            temporary = None
            result_marker = _filesystem_marker(os.fstat(descriptor))
        # macOS may attach provenance again when the inode is linked into its
        # final directory. Normalize through the still-held inode descriptor,
        # never by resolving the target pathname after the atomic mutation.
        _write_extended_attributes_fd(descriptor, display, metadata.xattrs)
        result_marker = _filesystem_marker(os.fstat(descriptor))
        os.fsync(descriptor)
        _recheck_target_at(parent, name, result_marker, display)
        _fsync_directory_fd(parent)
        return result_marker
    except (OSError, InstallerError) as exc:
        error = exc if isinstance(exc, InstallerError) else InstallerError(
            f"could not write managed artifact: {display}"
        )
        if mutated:
            raise _MutationAppliedError(str(error), result_marker) from exc
        if isinstance(exc, InstallerError):
            raise
        raise error from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary is not None:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
        os.close(parent)


def _fsync_directory_fd(descriptor: int) -> None:
    os.fsync(descriptor)


def _create_directory(plan: InstallPlan, directory: DirectoryRef) -> None:
    root = _root(plan, directory.scope)
    _inspect_managed_path(root, directory.path, expect_directory=True)
    target = root / directory.path
    if _path_exists(target):
        raise InstallerError(f"directory changed after planning: {directory.path}")
    try:
        target.mkdir(mode=0o755)
    except OSError as exc:
        raise InstallerError(f"could not create managed directory: {directory.path}") from exc


def _remove_directory(plan: InstallPlan, directory: DirectoryRef) -> None:
    root = _root(plan, directory.scope)
    _inspect_managed_path(root, directory.path, expect_directory=True)
    try:
        (root / directory.path).rmdir()
    except OSError as exc:
        raise InstallerError(f"could not remove managed directory: {directory.path}") from exc


def _replace(
    target: Path,
    content: bytes | None,
    metadata: FileMetadata | None,
    *,
    create_only: bool = False,
) -> None:
    mutated = False
    if content is None:
        try:
            target.unlink()
            mutated = True
            _fsync_directory(target.parent)
        except FileNotFoundError:
            return
        except OSError as exc:
            error = InstallerError(f"could not remove managed artifact: {target}")
            if mutated:
                raise _MutationAppliedError(str(error)) from exc
            raise error from exc
        return
    if metadata is None:
        raise InstallerError(f"missing metadata for managed artifact: {target}")
    descriptor: int | None = None
    temporary: str | None = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        os.fchmod(descriptor, metadata.mode)
        os.fchown(descriptor, metadata.uid, metadata.gid)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if metadata.atime_ns is not None and metadata.mtime_ns is not None:
            os.utime(
                temporary,
                ns=(metadata.atime_ns, metadata.mtime_ns),
                follow_symlinks=False,
            )
        _write_extended_attributes(Path(temporary), metadata.xattrs)
        if create_only:
            try:
                os.link(temporary, target, follow_symlinks=False)
            except FileExistsError as exc:
                raise InstallerError(f"target changed after planning: {target}") from exc
            mutated = True
            os.unlink(temporary)
        else:
            os.replace(temporary, target)
            mutated = True
        temporary = None
        _fsync_directory(target.parent)
    except OSError as exc:
        error = InstallerError(f"could not write managed artifact: {target}")
        if mutated:
            raise _MutationAppliedError(str(error)) from exc
        raise error from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(directory, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _new_change(
    path: Path,
    before: bytes | None,
    after: bytes | None,
    action: str,
    *,
    scope: str = "repo",
    mode: int = 0o644,
) -> Change:
    return Change(
        path,
        before,
        after,
        action,
        scope=scope,
        before_metadata=None,
        after_metadata=_default_metadata(mode) if after is not None else None,
    )


def _default_metadata(mode: int) -> FileMetadata:
    return FileMetadata(mode, os.getuid(), os.getgid(), None, None, ())


def _root(plan: InstallPlan, scope: str) -> Path:
    if scope == "repo":
        return plan.repo
    if scope == "trusted":
        return plan.trusted_root
    raise InstallerError(f"unknown installer target scope: {scope}")


def _target(plan: InstallPlan, path: Path, scope: str) -> Path:
    return _root(plan, scope) / path


def _action(
    relative: Path, changes: Iterable[Change], artifact: Mapping[str, Any]
) -> dict[str, Any]:
    change_list = list(changes)
    action = change_list[0].action if change_list else "adopt"
    result: dict[str, Any] = {
        "path": relative.as_posix(),
        "action": action,
        "owned": bool(artifact.get("owned")),
    }
    if change_list:
        result["diff"] = _diff(relative, change_list[0].before, change_list[0].after)
    return result


def _operation_action(
    relative: Path,
    action: str,
    scope: str,
    trusted_root: Path,
    *,
    before: bytes | None = None,
    after: bytes | None = None,
) -> dict[str, Any]:
    path = str(trusted_root / relative) if scope == "trusted" else relative.as_posix()
    result: dict[str, Any] = {
        "path": path,
        "action": action,
        "scope": scope,
        "owned": True,
    }
    if before is not None or after is not None:
        result["diff"] = _diff(Path(path), before, after)
    return result


def _diff(path: Path, before: bytes | None, after: bytes | None) -> str:
    before_text = "" if before is None else before.decode(errors="replace")
    after_text = "" if after is None else after.decode(errors="replace")
    return "".join(
        difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def _canonical_json(value: Mapping[str, Any]) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _is_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _path_exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise InstallerError(f"could not inspect managed path: {path}") from exc
    return True
