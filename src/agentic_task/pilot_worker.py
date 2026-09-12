"""Run one exact, policy-bound autonomous worker for the example-consumer pilot.

This is a trusted host-side controller.  It calls a provider API directly,
keeps all Git/governance/attestation credentials out of model input, and uses
Docker only for the separately pinned, networkless verification container.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
import configparser
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
from typing import Any
from uuid import uuid4

from agentic_task.attestation import HMACWorkerAttestor
from agentic_task.governance_client import CredentialFileProvider, load_secret_text_file
from agentic_task.governance_git import run_bounded_process
from agentic_task.isolated_runner import IsolatedRunner
from agentic_task.model_provider import (
    AnthropicMessagesClient,
    OpenAIResponsesClient,
    ProviderCostRates,
    ProviderUsageBudget,
)
from agentic_task.remote import RemoteCoordinationBackend
from agentic_task.rollback import GitRollbackExecutor, HTTPSRollbackPublisher
from agentic_task.worker import (
    GitCandidateFetcher,
    GitSubmissionFetcher,
    VerificationPlan,
    WorkerController,
)
from agentic_task.worker_runtime import (
    DirectModelJSONAdapter,
    FsyncJSONLUsageSink,
    RuntimeEvent,
    WorkerBinding,
    WorkerDaemon,
    WorkerRuntimeError,
)
from agentic_task.verified_context import (
    VerifiedContextError,
    open_verified_directory,
    reject_fd_access_controls,
)

from agentic_task import pilot_service as pilot


PROJECT_ID = "example-consumer-pilot"
ORGANIZATION_ID = "example-consumer-pilot-org"
TARGET_BRANCH = "main"
ROLE_VALUES = frozenset(
    {"correctness", "security", "adjudicator", "integration", "monitor", "rollback"}
)
PROVIDER_RUNTIMES = {"openai": "codex", "anthropic": "claude"}
ISOLATED_ROLES = frozenset({"correctness", "security", "integration"})
HASH_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
MAX_PRIVATE_SECRET_BYTES = 65_536


class WorkerConfigurationError(RuntimeError):
    """Redacted, fail-closed worker startup error."""


@dataclass(frozen=True)
class WorkerIdentityConfig:
    principal_id: str
    human_principal_id: str
    delegation_root_id: str
    device_id: str
    clone_id: str
    worktree_id: str
    runtime: str
    model: str
    model_family: str
    role: str


@dataclass(frozen=True)
class WorkerPolicyConfig:
    binding: tuple[str, str, str]
    canonical_remote: str
    profile_hash: str
    provider: str
    model: str
    call_budget: ProviderUsageBudget
    assignment_budget: ProviderUsageBudget
    cost_rates: ProviderCostRates
    producer_id: str
    image_reference: str
    verification_command: tuple[str, ...]


def _required_path(environment: Mapping[str, str], name: str) -> Path:
    raw = environment.get(name)
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise WorkerConfigurationError(f"{name} must name an explicit path")
    return Path(raw)


def _required_string(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name)
    if not isinstance(value, str) or not value or value != value.strip():
        raise WorkerConfigurationError(f"{name} must be an explicit normalized value")
    return value


def _canonical_hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _read_private_bytes(path: Path, *, label: str, minimum_bytes: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise WorkerConfigurationError(f"{label} could not be opened safely") from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077
            or metadata.st_nlink != 1
            or metadata.st_size > MAX_PRIVATE_SECRET_BYTES
        ):
            raise WorkerConfigurationError(f"{label} is not a bounded owner-only file")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            value = handle.read(MAX_PRIVATE_SECRET_BYTES + 1).rstrip(b"\r\n")
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(value) < minimum_bytes or len(value) > MAX_PRIVATE_SECRET_BYTES or b"\x00" in value:
        raise WorkerConfigurationError(f"{label} contains invalid secret material")
    return value


def _require_executable(path: Path, expected_sha256: str, *, label: str) -> Path:
    """Bind one explicit executable without consulting PATH or following links."""

    if (
        not path.is_absolute()
        or path != Path(os.path.normpath(str(path)))
        or HASH_PATTERN.fullmatch(expected_sha256) is None
    ):
        raise WorkerConfigurationError(f"worker {label} binding is malformed")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    directory_flags = flags | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open("/", directory_flags)
    try:
        parts = path.parts[1:]
        for part in parts[:-1]:
            child = os.open(part, directory_flags, dir_fd=descriptor)
            metadata = os.fstat(child)
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid not in {0, os.geteuid()}
                or metadata.st_mode & 0o022
            ):
                os.close(child)
                raise WorkerConfigurationError(
                    f"worker {label} parent chain is not trusted"
                )
            os.close(descriptor)
            descriptor = child
        executable = os.open(parts[-1], flags, dir_fd=descriptor)
        try:
            metadata = os.fstat(executable)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid not in {0, os.geteuid()}
                or metadata.st_mode & 0o022
                or not metadata.st_mode & 0o111
                or (metadata.st_uid != 0 and metadata.st_nlink != 1)
            ):
                raise WorkerConfigurationError(
                    f"worker {label} executable is not trusted"
                )
            with os.fdopen(os.dup(executable), "rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            if digest != expected_sha256:
                raise WorkerConfigurationError(
                    f"worker {label} executable digest differs from policy"
                )
        finally:
            os.close(executable)
    except (OSError, IndexError) as exc:
        raise WorkerConfigurationError(f"worker {label} executable is unavailable") from exc
    finally:
        os.close(descriptor)
    return path


def _require_git_executable(path: Path, expected_sha256: str) -> Path:
    return _require_executable(path, expected_sha256, label="Git")


def _load_policy(
    bundle_path: Path,
    policy_evidence_key: bytes,
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Verify fresh signed protected evidence without granting the worker DB access."""

    bundle = pilot._load_json_object(bundle_path, "worker protected policy bundle")
    policy = bundle.get("policy")
    commit = bundle.get("policy_commit")
    try:
        canonical_remote = pilot.pilot_remote_identity(bundle.get("canonical_remote"))[0]
    except Exception as exc:
        raise WorkerConfigurationError("protected worker repository binding is invalid") from exc
    if not isinstance(policy, dict) or not isinstance(commit, str):
        raise WorkerConfigurationError("protected policy is inactive")
    registration = {
        "project_id": PROJECT_ID,
        "organization_id": ORGANIZATION_ID,
        "canonical_remote": canonical_remote,
        "git_host_repository_id": pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
        "service_identity": pilot.EXPECTED_SERVICE_IDENTITY,
        "target_branch": TARGET_BRANCH,
        "enabled": True,
        "active_policy_commit": commit,
        "active_policy_hash": _canonical_hash(policy),
        "policy_version": policy.get("policy_version"),
        "emergency_stopped_at": None,
    }
    try:
        evidence, verified_policy = pilot.derive_policy_evidence(
            bundle_path,
            registration,
            policy_evidence_key,
        )
    except Exception as exc:
        raise WorkerConfigurationError("protected worker policy evidence is unavailable") from exc
    if evidence.get("active") is not True or not isinstance(verified_policy, Mapping):
        raise WorkerConfigurationError("protected worker policy is inactive")
    return evidence, verified_policy


def _identity_config(
    catalog: pilot.PilotCatalog,
    *,
    principal_id: str,
    role: str,
) -> WorkerIdentityConfig:
    if role not in ROLE_VALUES:
        raise WorkerConfigurationError("worker role is not constitutional")
    matches = [
        record
        for record in catalog.principal_records
        if record.get("agent_principal_id") == principal_id
    ]
    if len(matches) != 1:
        raise WorkerConfigurationError("worker principal is absent or duplicated in the catalog")
    record = matches[0]
    worker_roles = record.get("worker_roles")
    if (
        not isinstance(worker_roles, list)
        or role not in worker_roles
        or record.get("available") is not True
        or record.get("model_family_verified") is not True
        or not isinstance(record.get("worker_id"), str)
    ):
        raise WorkerConfigurationError("worker principal is not available for the requested role")
    clone_id = record.get("clone_id")
    device_id = record.get("device_id")
    clones = [
        clone
        for clone in catalog.clones
        if clone.get("clone_id") == clone_id and clone.get("device_id") == device_id
    ]
    if len(clones) != 1:
        raise WorkerConfigurationError("worker clone is absent or differs from its device")
    principal = catalog.principals.get(principal_id)
    human_id = catalog.human_principals.get(principal_id)
    if principal is None or not isinstance(human_id, str):
        raise WorkerConfigurationError("worker constitutional identity is incomplete")
    return WorkerIdentityConfig(
        principal_id=principal_id,
        human_principal_id=human_id,
        delegation_root_id=principal.delegation_root_id,
        device_id=principal.device_id,
        clone_id=str(clone_id),
        worktree_id=clones[0]["worktree_id"],
        runtime=principal.runtime,
        model=principal.model,
        model_family=principal.model_family,
        role=role,
    )


def _policy_config(
    evidence: Mapping[str, Any],
    policy: Mapping[str, Any],
    identity: WorkerIdentityConfig,
    environment: Mapping[str, str],
) -> WorkerPolicyConfig:
    usage = policy.get("model_usage")
    profiles = usage.get("profiles") if isinstance(usage, Mapping) else None
    profile = profiles.get(identity.model) if isinstance(profiles, Mapping) else None
    families = policy.get("model_families")
    if (
        not isinstance(profile, Mapping)
        or profile.get("model") != identity.model
        or not isinstance(families, Mapping)
        or families.get(identity.model) != identity.model_family
    ):
        raise WorkerConfigurationError("protected policy has no exact model profile for this worker")
    provider = profile.get("provider")
    if provider not in PROVIDER_RUNTIMES or PROVIDER_RUNTIMES[provider] != identity.runtime:
        raise WorkerConfigurationError("model provider is incompatible with worker provenance")
    try:
        call_budget = ProviderUsageBudget(**profile["per_call"])
        assignment_budget = ProviderUsageBudget(**profile["per_assignment"])
        cost_rates = ProviderCostRates(**profile["cost_rates"])
    except (KeyError, TypeError, ValueError) as exc:
        raise WorkerConfigurationError("protected model usage profile is invalid") from exc

    attestation = policy.get("worker_attestation")
    if not isinstance(attestation, Mapping):
        raise WorkerConfigurationError("protected worker attestation policy is missing")
    image_reference = _required_string(environment, "AGENTIC_WORKER_VERIFICATION_IMAGE")
    raw_command = _required_string(environment, "AGENTIC_WORKER_VERIFICATION_COMMAND_JSON")
    try:
        command = json.loads(raw_command)
    except json.JSONDecodeError as exc:
        raise WorkerConfigurationError("worker verification command is invalid JSON") from exc
    image_name, separator, image_hash = image_reference.rpartition("@sha256:")
    if (
        not isinstance(command, list)
        or not 1 <= len(command) <= 64
        or not all(
            isinstance(item, str)
            and item
            and item == item.strip()
            and len(item) <= 1024
            and all(ord(character) >= 0x20 and ord(character) != 0x7F for character in item)
            for item in command
        )
        or not separator
        or not image_name
        or len(image_reference) > 512
        or any(ord(character) < 0x21 or ord(character) > 0x7E for character in image_reference)
        or HASH_PATTERN.fullmatch(image_hash) is None
        or f"sha256:{image_hash}" != attestation.get("image_digest")
        or _canonical_hash(command) != attestation.get("command_sha256")
        or attestation.get("image_digest") == f"sha256:{'0' * 64}"
        or attestation.get("command_sha256") == "0" * 64
    ):
        raise WorkerConfigurationError("worker verification artifact differs from policy")
    producer_id = attestation.get("producer_id")
    if (
        not isinstance(producer_id, str)
        or not producer_id
        or producer_id != producer_id.strip()
        or len(producer_id) > 128
        or any(ord(character) < 0x21 or ord(character) > 0x7E for character in producer_id)
    ):
        raise WorkerConfigurationError("worker attestation producer is invalid")
    binding = (
        str(evidence["policy_version"]),
        str(evidence["policy_commit"]),
        str(evidence["policy_hash"]),
    )
    canonical_remote = pilot.pilot_remote_identity(evidence.get("canonical_remote"))[0]
    return WorkerPolicyConfig(
        binding=binding,
        canonical_remote=canonical_remote,
        profile_hash=_canonical_hash(profile),
        provider=str(provider),
        model=identity.model,
        call_budget=call_budget,
        assignment_budget=assignment_budget,
        cost_rates=cost_rates,
        producer_id=producer_id,
        image_reference=image_reference,
        verification_command=tuple(command),
    )


class _PolicyBoundAdapter:
    """Refuse model calls after evidence staleness or an in-place policy swap."""

    def __init__(
        self,
        adapter: DirectModelJSONAdapter,
        resolver: Callable[[], tuple[Mapping[str, Any], Mapping[str, Any]]],
        config: WorkerPolicyConfig,
        model: str,
    ) -> None:
        self._adapter = adapter
        self._resolver = resolver
        self._binding = config.binding
        self._canonical_remote = config.canonical_remote
        self._profile_hash = config.profile_hash
        self._model = model

    def evaluate(self, context: Any) -> Any:
        try:
            evidence, policy = self._resolver()
            usage = policy.get("model_usage")
            profiles = usage.get("profiles") if isinstance(usage, Mapping) else None
            profile = profiles.get(self._model) if isinstance(profiles, Mapping) else None
            observed_binding = (
                str(evidence["policy_version"]),
                str(evidence["policy_commit"]),
                str(evidence["policy_hash"]),
            )
            if (
                observed_binding != self._binding
                or evidence.get("canonical_remote") != self._canonical_remote
                or _canonical_hash(profile) != self._profile_hash
            ):
                raise ValueError
        except Exception:
            raise WorkerRuntimeError(
                "session_identity_mismatch",
                "protected worker policy changed or became stale",
            ) from None
        return self._adapter.evaluate(context)


class ServiceBoundRemoteBackend:
    """Remove only exact bearer-owned bindings before calling the ASGI service."""

    def __init__(
        self,
        backend: RemoteCoordinationBackend,
        identity: WorkerIdentityConfig,
        session_id: str,
    ) -> None:
        self._backend = backend
        self._expected = {
            "organization_id": ORGANIZATION_ID,
            "project_id": PROJECT_ID,
            "human_principal_id": identity.human_principal_id,
            "agent_principal_id": identity.principal_id,
            "delegation_root_id": identity.delegation_root_id,
            "session_id": session_id,
        }

    def capabilities(self) -> Mapping[str, Any]:
        return self._backend.capabilities()

    def __getattr__(self, name: str) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
        operation = getattr(self._backend, name)
        if not callable(operation):
            raise AttributeError(name)

        def invoke(request: Mapping[str, Any]) -> Mapping[str, Any]:
            if not isinstance(request, Mapping):
                raise WorkerRuntimeError(
                    "session_identity_mismatch",
                    "worker request is not bound to its authenticated service identity",
                )
            payload = dict(request)
            for field, expected in self._expected.items():
                if field not in payload:
                    continue
                if payload[field] != expected:
                    raise WorkerRuntimeError(
                        "session_identity_mismatch",
                        "worker request differs from its authenticated service identity",
                    )
                payload.pop(field)
            forbidden = sorted(
                field
                for field in payload
                if field
                in {
                    "credential_id",
                    "credential_submission_id",
                    "credential_assignment_id",
                }
                or field.startswith(("_authenticated_", "_service_"))
            )
            if forbidden:
                raise WorkerRuntimeError(
                    "session_identity_mismatch",
                    "worker request contains an unverified service identity field",
                )
            return operation(payload)

        return invoke


class GitCredentialRunner:
    """Reload a credential only for the exact canonical HTTPS remote operation."""

    def __init__(
        self,
        token_path: Path,
        *,
        canonical_remote: str,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self._token_path = token_path
        self._canonical_remote = pilot.pilot_remote_identity(canonical_remote)[0]
        self._run = run

    def __call__(self, command: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        values = list(command)
        environment = dict(kwargs.pop("env", {}) or {})
        if self._canonical_remote not in values:
            return self._run(values, env=environment, **kwargs)
        if "GIT_CONFIG_COUNT" in environment or any(
            name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
            for name in environment
        ):
            raise WorkerConfigurationError("Git credential environment is not isolated")
        token = load_secret_text_file(self._token_path, label="GitHub worker credential")
        basic = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        environment.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            }
        )
        try:
            return self._run(values, env=environment, **kwargs)
        finally:
            token = ""
            basic = ""
            environment["GIT_CONFIG_VALUE_0"] = ""


class WorkerProcessLock:
    """Hold one exclusive owner-only process lock for a worker identity."""

    def __init__(
        self,
        path: Path,
        *,
        repository_binding: WorkerRepositoryBinding | None = None,
    ) -> None:
        self._repository_binding = repository_binding
        if not path.is_absolute() or path.parent.resolve() != path.parent:
            raise WorkerConfigurationError("worker lock path must be absolute and canonical")
        if not path.parent.is_dir():
            raise WorkerConfigurationError("worker lock parent directory is unavailable")
        parent = path.parent.stat()
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
            raise WorkerConfigurationError("worker lock parent is not owner controlled")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            self._descriptor = os.open(path, flags, 0o600)
            metadata = os.fstat(self._descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077
                or metadata.st_nlink != 1
            ):
                raise WorkerConfigurationError("worker lock is not an owner-only regular file")
            fcntl.flock(self._descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, WorkerConfigurationError) as exc:
            descriptor = getattr(self, "_descriptor", None)
            if descriptor is not None:
                os.close(descriptor)
            raise WorkerConfigurationError("another worker process owns this identity") from exc

    def close(self) -> None:
        descriptor = getattr(self, "_descriptor", None)
        if descriptor is not None:
            os.close(descriptor)
            self._descriptor = None
        binding = getattr(self, "_repository_binding", None)
        if binding is not None:
            binding.close()
            self._repository_binding = None


_WORKER_GIT_ENVIRONMENT = {
    "PATH": "/usr/bin:/bin",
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
_WORKER_GIT_CONFIG = (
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
    "-c",
    "commit.gpgSign=false",
)


def _stable_directory_marker(metadata: os.stat_result) -> tuple[int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        stat.S_IMODE(metadata.st_mode),
        metadata.st_uid,
    )


def _stable_file_marker(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_uid,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


@dataclass(frozen=True)
class _BoundWorkerFile:
    marker: tuple[int, ...]
    sha256: str


def _read_worker_file(
    parent_fd: int,
    name: str,
    display: Path,
    *,
    maximum: int,
    required: bool,
) -> tuple[_BoundWorkerFile | None, bytes]:
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        if not required:
            return None, b""
        raise WorkerConfigurationError(f"worker {display.name} is unavailable") from None
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_uid not in {0, os.geteuid()}
        or stat.S_IMODE(before.st_mode) & 0o022
        or before.st_nlink != 1
        or before.st_size > maximum
    ):
        raise WorkerConfigurationError(f"worker {display.name} is not safely bound")
    descriptor = os.open(
        name,
        os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        dir_fd=parent_fd,
    )
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise WorkerConfigurationError(f"worker {display.name} changed while opening")
        reject_fd_access_controls(descriptor, display)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(65_536, maximum + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > maximum:
                raise WorkerConfigurationError(f"worker {display.name} exceeded its limit")
        after = os.fstat(descriptor)
        if _stable_file_marker(opened) != _stable_file_marker(after):
            raise WorkerConfigurationError(f"worker {display.name} changed while reading")
        content = b"".join(chunks)
        return (
            _BoundWorkerFile(
                marker=_stable_file_marker(opened),
                sha256=hashlib.sha256(content).hexdigest(),
            ),
            content,
        )
    finally:
        os.close(descriptor)


def _pointer_path(content: bytes, *, parent: Path, prefix: bytes = b"") -> Path:
    if prefix and not content.startswith(prefix):
        raise WorkerConfigurationError("worker Git indirection is malformed")
    value = content[len(prefix) :]
    if b"\x00" in value or value.count(b"\n") > 1:
        raise WorkerConfigurationError("worker Git indirection is malformed")
    try:
        text = value.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError as exc:
        raise WorkerConfigurationError("worker Git indirection is not UTF-8") from exc
    if not text:
        raise WorkerConfigurationError("worker Git indirection is empty")
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = parent / candidate
    candidate = Path(os.path.normpath(os.fspath(candidate)))
    if not candidate.is_absolute():
        raise WorkerConfigurationError("worker Git indirection is not canonical")
    return candidate


def _audit_worker_config(content: bytes, canonical_remote: str) -> None:
    try:
        text = content.decode("utf-8", errors="strict")
        parser = configparser.RawConfigParser(interpolation=None, strict=True)
        parser.read_string(text)
    except (UnicodeDecodeError, configparser.Error) as exc:
        raise WorkerConfigurationError("worker Git configuration is malformed") from exc
    origin_urls: list[str] = []
    for section in parser.sections():
        normalized = section.strip().lower()
        if normalized == 'remote "origin"':
            for key, value in parser.items(section):
                if key.lower() not in {"url", "fetch", "tagopt", "prune"}:
                    raise WorkerConfigurationError("worker Git configuration is unsafe")
                if key.lower() == "url":
                    origin_urls.append(value)
            continue
        if normalized.startswith("remote "):
            raise WorkerConfigurationError("worker Git configuration has an extra remote")
        if normalized == "core":
            allowed = {
                "repositoryformatversion",
                "filemode",
                "bare",
                "logallrefupdates",
                "ignorecase",
                "precomposeunicode",
            }
            if any(key.lower() not in allowed for key, _ in parser.items(section)):
                raise WorkerConfigurationError("worker Git core configuration is unsafe")
            continue
        if normalized == "extensions":
            if any(key.lower() != "objectformat" for key, _ in parser.items(section)):
                raise WorkerConfigurationError("worker Git extensions are unsupported")
            continue
        if normalized == "user" or normalized.startswith("branch "):
            continue
        raise WorkerConfigurationError("worker Git configuration has an unsupported section")
    if origin_urls != [canonical_remote]:
        raise WorkerConfigurationError("worker repository origin is outside the pilot")


@dataclass(frozen=True)
class _WorkerRepositorySnapshot:
    repository_marker: tuple[int, int, int, int]
    git_marker_kind: str
    git_marker: _BoundWorkerFile | None
    git_directory: Path
    git_directory_marker: tuple[int, int, int, int]
    common_pointer: _BoundWorkerFile | None
    common_directory: Path
    common_directory_marker: tuple[int, int, int, int]
    common_config: _BoundWorkerFile
    worktree_config: _BoundWorkerFile | None


def _capture_worker_repository(
    path: Path, canonical_remote: str
) -> _WorkerRepositorySnapshot:
    repo_fd = open_verified_directory(path, "worker repository")
    try:
        repository_marker = os.fstat(repo_fd)
        if repository_marker.st_uid != os.geteuid():
            raise WorkerConfigurationError("worker repository is not owner controlled")
        git_entry = os.stat(".git", dir_fd=repo_fd, follow_symlinks=False)
        if stat.S_ISDIR(git_entry.st_mode):
            git_marker_kind = "directory"
            git_marker = None
            git_directory = path / ".git"
        else:
            git_marker_kind = "file"
            git_marker, git_content = _read_worker_file(
                repo_fd,
                ".git",
                path / ".git",
                maximum=4096,
                required=True,
            )
            git_directory = _pointer_path(
                git_content, parent=path, prefix=b"gitdir:"
            )
    finally:
        os.close(repo_fd)

    git_fd = open_verified_directory(git_directory, "worker Git directory")
    try:
        git_directory_marker = _stable_directory_marker(os.fstat(git_fd))
        common_pointer, common_content = _read_worker_file(
            git_fd,
            "commondir",
            git_directory / "commondir",
            maximum=4096,
            required=False,
        )
        common_directory = (
            git_directory
            if common_pointer is None
            else _pointer_path(common_content, parent=git_directory)
        )
        worktree_config, _ = _read_worker_file(
            git_fd,
            "config.worktree",
            git_directory / "config.worktree",
            maximum=1_048_576,
            required=False,
        )
        if worktree_config is not None:
            raise WorkerConfigurationError("worker worktree Git configuration is unsupported")
    finally:
        os.close(git_fd)

    common_fd = open_verified_directory(common_directory, "worker Git common directory")
    try:
        common_directory_marker = _stable_directory_marker(os.fstat(common_fd))
        common_config, config_content = _read_worker_file(
            common_fd,
            "config",
            common_directory / "config",
            maximum=1_048_576,
            required=True,
        )
        assert common_config is not None
    finally:
        os.close(common_fd)
    object_info_fd = open_verified_directory(
        common_directory / "objects/info", "worker Git object-info directory"
    )
    try:
        alternates, _ = _read_worker_file(
            object_info_fd,
            "alternates",
            common_directory / "objects/info/alternates",
            maximum=4096,
            required=False,
        )
        if alternates is not None:
            raise WorkerConfigurationError("worker Git object alternates are unsupported")
    finally:
        os.close(object_info_fd)
    _audit_worker_config(config_content, canonical_remote)
    return _WorkerRepositorySnapshot(
        repository_marker=_stable_directory_marker(repository_marker),
        git_marker_kind=git_marker_kind,
        git_marker=git_marker,
        git_directory=git_directory,
        git_directory_marker=git_directory_marker,
        common_pointer=common_pointer,
        common_directory=common_directory,
        common_directory_marker=common_directory_marker,
        common_config=common_config,
        worktree_config=worktree_config,
    )


class WorkerRepositoryBinding:
    """Retain and recheck the exact worker repository topology for its lifetime."""

    def __init__(
        self,
        path: Path,
        canonical_remote: str,
        git_executable: Path,
        git_sha256: str,
    ) -> None:
        canonical_remote = pilot.pilot_remote_identity(canonical_remote)[0]
        if not path.is_absolute() or path != Path(os.path.normpath(os.fspath(path))):
            raise WorkerConfigurationError(
                "worker repository must be an absolute canonical directory"
            )
        self.repository = path
        self.git_executable = git_executable
        self.git_sha256 = git_sha256
        self.canonical_remote = canonical_remote
        self._snapshot = _capture_worker_repository(path, canonical_remote)
        self._repo_fd = open_verified_directory(path, "worker repository")
        self._git_fd = open_verified_directory(
            self._snapshot.git_directory, "worker Git directory"
        )
        self._common_fd = open_verified_directory(
            self._snapshot.common_directory, "worker Git common directory"
        )
        self.recheck()

    def recheck(self) -> None:
        _require_git_executable(self.git_executable, self.git_sha256)
        if (
            _stable_directory_marker(os.fstat(self._repo_fd))
            != self._snapshot.repository_marker
            or _stable_directory_marker(os.fstat(self._git_fd))
            != self._snapshot.git_directory_marker
            or _stable_directory_marker(os.fstat(self._common_fd))
            != self._snapshot.common_directory_marker
            or _capture_worker_repository(self.repository, self.canonical_remote)
            != self._snapshot
        ):
            raise WorkerConfigurationError("worker repository binding changed")
        command = [
            str(self.git_executable),
            *_WORKER_GIT_CONFIG,
            "-C",
            str(self.repository),
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--absolute-git-dir",
            "--git-common-dir",
        ]
        result = run_bounded_process(
            command,
            timeout=10,
            environment=_WORKER_GIT_ENVIRONMENT,
            maximum=16_384,
        )
        try:
            top, git_dir, common_dir = result.stdout.decode("utf-8", "strict").splitlines()
        except (UnicodeDecodeError, ValueError):
            raise WorkerConfigurationError("worker Git topology could not be verified") from None
        if (
            result.returncode != 0
            or Path(top) != self.repository
            or Path(git_dir) != self._snapshot.git_directory
            or Path(common_dir) != self._snapshot.common_directory
        ):
            raise WorkerConfigurationError("worker Git topology changed")
        if _capture_worker_repository(self.repository, self.canonical_remote) != self._snapshot:
            raise WorkerConfigurationError("worker repository changed during verification")

    def run(
        self, command: Sequence[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if kwargs.pop("capture_output", True) is not True or kwargs.pop("shell", False):
            raise WorkerConfigurationError("worker Git runner requires bounded pipe capture")
        text = kwargs.pop("text", True)
        check = kwargs.pop("check", False)
        timeout = float(kwargs.pop("timeout", 30))
        environment = kwargs.pop("env", _WORKER_GIT_ENVIRONMENT)
        if kwargs:
            raise WorkerConfigurationError("worker Git runner received unsupported options")
        self.recheck()
        try:
            raw = run_bounded_process(
                [str(value) for value in command],
                timeout=timeout,
                environment=environment,
                maximum=4 * 1_048_576,
            )
        finally:
            self.recheck()
        stdout: Any = raw.stdout.decode("utf-8", "replace") if text else raw.stdout
        stderr: Any = raw.stderr.decode("utf-8", "replace") if text else raw.stderr
        result = subprocess.CompletedProcess(raw.args, raw.returncode, stdout, stderr)
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode, result.args, output=result.stdout, stderr=result.stderr
            )
        return result

    def close(self) -> None:
        for name in ("_common_fd", "_git_fd", "_repo_fd"):
            descriptor = getattr(self, name, -1)
            if descriptor >= 0:
                os.close(descriptor)
                setattr(self, name, -1)


def _require_repository(
    path: Path,
    canonical_remote: str,
    git_executable: Path,
    git_sha256: str,
) -> WorkerRepositoryBinding:
    try:
        return WorkerRepositoryBinding(
            path,
            canonical_remote,
            git_executable,
            git_sha256,
        )
    except (OSError, VerifiedContextError) as exc:
        raise WorkerConfigurationError("worker repository could not be bound safely") from exc


def _require_distinct_private_files(paths: Sequence[Path]) -> None:
    observed: set[tuple[int, int]] = set()
    for path in paths:
        try:
            metadata = path.lstat()
        except OSError as exc:
            raise WorkerConfigurationError("worker secret file is unavailable") from exc
        key = (metadata.st_dev, metadata.st_ino)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077
            or metadata.st_nlink != 1
            or key in observed
        ):
            raise WorkerConfigurationError(
                "worker secret files must be distinct owner-only regular files"
            )
        observed.add(key)


def _provider(
    config: WorkerPolicyConfig,
    api_key_path: Path,
) -> OpenAIResponsesClient | AnthropicMessagesClient:
    def key_provider() -> str:
        return load_secret_text_file(api_key_path, label="model provider API key")

    common = {
        "model": config.model,
        "api_key_provider": key_provider,
        "call_budget": config.call_budget,
        "cost_rates": config.cost_rates,
        "max_output_tokens": config.call_budget.max_output_tokens,
    }
    if config.provider == "openai":
        return OpenAIResponsesClient(**common)
    if config.provider == "anthropic":
        return AnthropicMessagesClient(**common)
    raise WorkerConfigurationError("protected model provider is unsupported")


def _successful_session(
    response: Mapping[str, Any], identity: WorkerIdentityConfig
) -> tuple[str, str]:
    session = response.get("session") if response.get("ok") is True else None
    if not isinstance(session, Mapping):
        raise WorkerConfigurationError("worker session could not be started")
    session_id = session.get("session_id")
    expected = {
        "project_id": PROJECT_ID,
        "agent_principal_id": identity.principal_id,
        "clone_id": identity.clone_id,
        "worktree_id": identity.worktree_id,
        "delegation_root_id": identity.delegation_root_id,
        "device_id": identity.device_id,
        "human_principal_id": identity.human_principal_id,
        "runtime": identity.runtime,
        "model": identity.model,
        "roles": [identity.role],
        "status": "active",
    }
    if (
        not isinstance(session_id, str)
        or not session_id
        or any(session.get(name) != value for name, value in expected.items())
        or not isinstance(session.get("credential_id"), str)
    ):
        raise WorkerConfigurationError("started session differs from constitutional identity")
    return session_id, str(session["credential_id"])


def _binding_request_id_factory(
    session_id: str,
    credential_id: str,
    *,
    delivery_attempt: str = "",
) -> Callable[[str, str], str]:
    binding = f"{session_id}\0{credential_id}"
    if delivery_attempt:
        binding += f"\0{delivery_attempt}"
    namespace = hashlib.sha256(
        binding.encode("utf-8")
    ).hexdigest()[:32]

    def request_id(operation: str, subject: str) -> str:
        subject_hash = hashlib.sha256(subject.encode("utf-8")).hexdigest()[:24]
        return f"worker:{operation}:{namespace}:{subject_hash}"

    return request_id


def _start_session_request_id(principal_id: str, token: str) -> str:
    fingerprint = hashlib.sha256(
        f"{principal_id}\0{token}".encode("utf-8")
    ).hexdigest()
    return f"worker:start-session:{fingerprint}"


def _confirm_live_session(backend: ServiceBoundRemoteBackend, session_id: str) -> None:
    request_id = f"worker:start-confirm:{uuid4()}"
    try:
        response = backend.heartbeat(
            {
                "session_id": session_id,
                "request_id": request_id,
                "idempotency_key": request_id,
            }
        )
    except Exception:
        raise WorkerConfigurationError("started worker session is not live") from None
    if not isinstance(response, Mapping) or response.get("ok") is not True:
        raise WorkerConfigurationError("started worker session is not live")


def _attach_watcher_session(
    bootstrap: RemoteCoordinationBackend, identity: WorkerIdentityConfig,
) -> tuple[str, str]:
    # Reuse the same strict receipt validator as the watcher, then bind
    # every constitutional field to this worker's protected catalog.
    from agentic_task.pilot_watcher import _SessionLease

    lease = _SessionLease(bootstrap, {
        "AGENTIC_WATCHER_PROJECT_ID": PROJECT_ID,
        "AGENTIC_WATCHER_CLONE_ID": identity.clone_id,
        "AGENTIC_WATCHER_WORKTREE_ID": identity.worktree_id,
        "AGENTIC_WATCHER_ROLE": identity.role,
        "AGENTIC_WATCHER_RUNTIME": identity.runtime,
        "AGENTIC_WATCHER_MODEL": identity.model,
    })
    lease.renew()
    return _successful_session(
        {"ok": True, "session": {**lease.binding, **lease._identity, "status": "active"}}, identity
    )


def build_daemon(
    environment: Mapping[str, str],
    *,
    event_sink: Callable[[RuntimeEvent], None] | None = None,
    delivery_id: str | None = None,
) -> tuple[WorkerDaemon, WorkerProcessLock]:
    principal_id = _required_string(environment, "AGENTIC_WORKER_PRINCIPAL_ID")
    role = _required_string(environment, "AGENTIC_WORKER_ROLE")
    governance_url = _required_string(environment, "AGENTIC_GOVERNANCE_URL")
    repository_path = _required_path(environment, "AGENTIC_WORKER_REPOSITORY")
    catalog_path = _required_path(environment, "AGENTIC_WORKER_CATALOG_FILE")
    git_sha256 = _required_string(environment, "AGENTIC_GIT_SHA256")
    git_executable = _require_git_executable(
        _required_path(environment, "AGENTIC_GIT_EXECUTABLE"),
        git_sha256,
    )
    docker_executable = _require_executable(
        _required_path(environment, "AGENTIC_DOCKER_EXECUTABLE"),
        _required_string(environment, "AGENTIC_DOCKER_SHA256"),
        label="Docker",
    )

    governance_token_path = _required_path(environment, "AGENTIC_GOVERNANCE_TOKEN_FILE")
    policy_key_path = _required_path(environment, "AGENTIC_POLICY_EVIDENCE_KEY_FILE")
    attestation_key_path = _required_path(environment, "AGENTIC_WORKER_ATTESTATION_KEY_FILE")
    model_key_path = _required_path(environment, "AGENTIC_MODEL_API_KEY_FILE")
    git_read_path = _required_path(environment, "AGENTIC_GIT_READ_TOKEN_FILE")
    secret_paths = [
        governance_token_path,
        policy_key_path,
        attestation_key_path,
        model_key_path,
        git_read_path,
    ]
    rollback_token_path: Path | None = None
    if role == "rollback":
        rollback_token_path = _required_path(environment, "AGENTIC_ROLLBACK_GIT_TOKEN_FILE")
        secret_paths.append(rollback_token_path)
    elif environment.get("AGENTIC_ROLLBACK_GIT_TOKEN_FILE"):
        raise WorkerConfigurationError("non-rollback worker may not receive Git write authority")
    _require_distinct_private_files(secret_paths)

    policy_key = _read_private_bytes(
        policy_key_path,
        label="policy evidence key",
        minimum_bytes=32,
    )
    bundle_path = _required_path(environment, "AGENTIC_POLICY_BUNDLE_FILE")
    def resolver() -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        return _load_policy(bundle_path, policy_key)

    evidence, policy = resolver()
    canonical_remote = pilot.pilot_remote_identity(evidence.get("canonical_remote"))[0]
    repository_binding = _require_repository(
        repository_path,
        canonical_remote,
        git_executable,
        git_sha256,
    )
    repository = repository_binding.repository
    catalog = pilot.load_worker_catalog(catalog_path, canonical_remote=canonical_remote)
    identity = _identity_config(catalog, principal_id=principal_id, role=role)
    policy_config = _policy_config(evidence, policy, identity, environment)

    ledger_path = _required_path(environment, "AGENTIC_MODEL_USAGE_LEDGER_FILE")
    ledger = FsyncJSONLUsageSink(ledger_path)
    direct = DirectModelJSONAdapter(
        _provider(policy_config, model_key_path),
        repository=repository,
        git_executable=git_executable,
        assignment_budget=policy_config.assignment_budget,
        usage_event_sink=ledger,
    )
    adapter = _PolicyBoundAdapter(direct, resolver, policy_config, identity.model)

    attestation_key = _read_private_bytes(
        attestation_key_path,
        label="worker attestation key",
        minimum_bytes=32,
    )
    attestor = HMACWorkerAttestor(
        attestation_key,
        producer_id=policy_config.producer_id,
        image_digest=policy_config.image_reference.rsplit("@", 1)[1],
        command_sha256=_canonical_hash(list(policy_config.verification_command)),
    )
    read_runner = GitCredentialRunner(
        git_read_path,
        canonical_remote=policy_config.canonical_remote,
        run=repository_binding.run,
    )
    submission_fetcher = GitSubmissionFetcher(
        repository,
        remote_url=policy_config.canonical_remote,
        git_executable=git_executable,
        run=read_runner,
    )
    candidate_fetcher = GitCandidateFetcher(
        remote_url=policy_config.canonical_remote,
        git_executable=git_executable,
        run=read_runner,
    )
    isolated_runner: IsolatedRunner | None = None
    verification_plan: VerificationPlan | None = None
    if role in ISOLATED_ROLES:
        isolated_runner = IsolatedRunner(
            policy_config.image_reference,
            git=git_executable,
            docker=docker_executable,
        )
        verification_plan = VerificationPlan(
            repository=repository,
            command=policy_config.verification_command,
            image_digest=policy_config.image_reference,
        )

    rollback_executor: GitRollbackExecutor | None = None
    if role == "rollback":
        assert rollback_token_path is not None
        rollback_executor = GitRollbackExecutor(
            repository,
            HTTPSRollbackPublisher(
                policy_config.canonical_remote,
                run=GitCredentialRunner(
                    rollback_token_path,
                    canonical_remote=policy_config.canonical_remote,
                    run=repository_binding.run,
                ),
            ),
        )

    credential_provider = CredentialFileProvider(governance_token_path)
    delivery_attempt = f"{delivery_id}:{uuid4()}" if delivery_id is not None else ""

    def binding_factory() -> WorkerBinding:
        repository_binding.recheck()
        current_evidence, current_policy = resolver()
        current_config = _policy_config(current_evidence, current_policy, identity, environment)
        if (
            current_config.binding != policy_config.binding
            or current_config.profile_hash != policy_config.profile_hash
            or current_config.canonical_remote != policy_config.canonical_remote
        ):
            raise WorkerConfigurationError("worker process must restart after a policy change")
        bootstrap_credential = credential_provider.get_credential()
        request_id = _start_session_request_id(principal_id, bootstrap_credential.token)
        bootstrap = RemoteCoordinationBackend(governance_url, lambda: bootstrap_credential)
        session_request = {
                "request_id": request_id,
                "idempotency_key": request_id,
                "clone_id": identity.clone_id,
                "worktree_id": identity.worktree_id,
                "roles": [identity.role],
                "runtime": identity.runtime,
                "model": identity.model,
        }
        if delivery_id is None:
            response = bootstrap.start_session(session_request)
            session_id, credential_id = _successful_session(response, identity)
        else:
            session_id, credential_id = _attach_watcher_session(bootstrap, identity)
        request_id_factory = _binding_request_id_factory(
            session_id, credential_id, delivery_attempt=delivery_attempt
        )
        polling = ServiceBoundRemoteBackend(
            RemoteCoordinationBackend(governance_url, credential_provider.get_credential),
            identity,
            session_id,
        )
        _confirm_live_session(polling, session_id)

        def scoped_backend(token: str) -> ServiceBoundRemoteBackend:
            from agentic_task.governance_client import decode_bearer_credential

            return ServiceBoundRemoteBackend(
                RemoteCoordinationBackend(
                    governance_url,
                    lambda: decode_bearer_credential(token),
                ),
                identity,
                session_id,
            )

        controller = WorkerController(
            polling,
            scoped_backend,
            adapter,
            session_id=session_id,
            agent_principal_id=identity.principal_id,
            role=identity.role,
            request_id_factory=request_id_factory,
            isolated_runner=isolated_runner,
            verification_plan=verification_plan,
            submission_fetcher=submission_fetcher,
            candidate_fetcher=(
                candidate_fetcher
                if role in {"correctness", "security", "integration"}
                else None
            ),
            rollback_executor=rollback_executor,
            worker_attestor=attestor,
            repository_guard=repository_binding.recheck,
        )
        repository_binding.recheck()
        return WorkerBinding(
            controller=controller,
            heartbeat_backend=polling,
            session_id=session_id,
            stop_session_on_shutdown=delivery_id is None,
        )

    process_lock = WorkerProcessLock(
        _required_path(environment, "AGENTIC_WORKER_LOCK_FILE"),
        repository_binding=repository_binding,
    )
    daemon = WorkerDaemon(binding_factory, event_sink=event_sink)
    return daemon, process_lock


def _stdout_event(event: RuntimeEvent) -> None:
    print(json.dumps(event.as_dict(), sort_keys=True, separators=(",", ":")), flush=True)


def main() -> int:
    process_lock: WorkerProcessLock | None = None
    try:
        if sys.argv[1:] not in ([], ["--delivery-stdin"]):
            raise WorkerConfigurationError("worker accepts only --delivery-stdin")
        delivery = None
        if sys.argv[1:]:
            raw = sys.stdin.buffer.read(65537)
            if len(raw) > 65536:
                raise WorkerConfigurationError("delivery input exceeds its bound")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise WorkerConfigurationError("delivery input must be an object")
            delivery = {name: payload.get(name) for name in ("delivery_id", "signature")}
            if any(not isinstance(value, str) or not value or len(value) > 512
                   for value in delivery.values()):
                raise WorkerConfigurationError("delivery selector is malformed")
        daemon, process_lock = build_daemon(
            os.environ, event_sink=_stdout_event,
            **({"delivery_id": delivery["delivery_id"]} if delivery is not None else {}),
        )
        def stop(signum: int, _frame: Any) -> None:
            daemon.stop()
            if delivery is not None:
                # No handled receipt is claimed after operator cancellation.
                raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        if delivery is None:
            daemon.run()
        else:
            daemon.run_delivery(delivery)
    except (WorkerConfigurationError, ValueError, OSError) as exc:
        print(f"pilot worker startup failed: {exc}", file=sys.stderr)
        return 2
    except Exception:
        # Runtime/API exceptions may contain credential-bearing input. The
        # watcher needs a failure exit code, never an exception traceback.
        print("pilot worker execution failed", file=sys.stderr)
        return 1
    finally:
        if process_lock is not None:
            process_lock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
