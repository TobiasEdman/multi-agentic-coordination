"""Runtime-neutral online pre-write hook for opted-in repositories.

The hook contains no ownership policy of its own.  It maps a supported host
tool call to concrete repository paths and asks the canonical coordination
client to authorize those paths.  Repository discovery remains dual opt-in:
absent, invalid, disabled, or mismatched registrations are a no-op, while an
otherwise active repository fails closed on every ambiguous or unavailable
authorization.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any, Callable, Mapping

from agentic_task.active_binding_contract import (
    ACTIVE_BINDING_RECEIPT_FIELDS,
    ACTIVE_BINDING_SCHEMA_VERSION,
    ACTIVE_BINDING_SIGNATURE_ALGORITHM,
    active_binding_sha256,
)
from agentic_task.governance_client import (
    ActivatedRemote,
    GovernanceClientError,
    activate_remote,
    derive_target_branch,
    load_secret_json_file,
)
from agentic_task.governance_policy import (
    normalize_remote,
    policy_content_hash,
    policy_from_protected_branch,
    validate_policy,
)
from agentic_task.remote import RemoteCoordinationError
from agentic_task.verified_context import VerifiedContextError, require_verified_repo


TARGET_BRANCH_ENV = "AGENTIC_GOVERNANCE_TARGET_BRANCH"
SESSION_ENV = "AGENTIC_GOVERNANCE_SESSION_ID"
TASK_ENV = "AGENTIC_GOVERNANCE_TASK_ID"
FENCING_TOKEN_ENV = "AGENTIC_GOVERNANCE_FENCING_TOKEN"
ACTIVE_BINDING_FILE_ENV = "AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE"

# Subprocess queries must not consult the caller-controlled $PATH; the
# sanitized launcher is not guaranteed to be the only invocation path.
_PINNED_ENVIRONMENT = {
    "HOME": "/nonexistent",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "PATH": "/nonexistent",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_GRAFT_FILE": "/dev/null",
}

_PATCH_PATH_PREFIXES = (
    "*** Add File: ",
    "*** Delete File: ",
    "*** Update File: ",
    "*** Move to: ",
)
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_INTRINSIC_READ_TOOLS = frozenset({"Read", "Glob", "Grep", "view_image", "update_plan"})


class PreWriteError(RuntimeError):
    """Safe rejection surfaced to the runtime without sensitive details."""


@dataclass(frozen=True, slots=True)
class WriteContext:
    session_id: str
    task_id: str
    fencing_token: int


@dataclass(frozen=True, slots=True)
class ActiveBinding:
    repository_root: Path
    organization_id: str
    project_id: str
    canonical_remote: str
    git_host_repository_id: str
    target_branch: str
    policy_version: str
    policy_commit: str
    policy_hash: str
    service_identity: str
    adapter_sha256: str
    git_executable: Path
    git_sha256: str
    allowed_read_tools: frozenset[str]
    active_binding_id: str
    active_binding_sha256: str
    active_binding_signature_algorithm: str
    active_binding_signing_key_id: str
    active_binding_signature: str
    active_binding_registered_at: str
    active_binding_expires_at: str
    active_binding_status: str
    bound_agent_principal_id: str
    bound_human_principal_id: str
    bound_delegation_root_id: str
    bound_session_id: str
    bound_credential_id: str


Activator = Callable[[Path, str | None], ActivatedRemote]
OptInProbe = Callable[[Path, str | None], tuple[bool, str | None]]
BindingLoader = Callable[[Path, Mapping[str, str]], ActiveBinding | None]
BindingVerifier = Callable[[Path, ActiveBinding], None]


def _deny(reason: str) -> Mapping[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _git_root(cwd: Path, git: Path) -> Path | None:
    result = subprocess.run(
        [str(git), "-C", str(cwd), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
        env=_PINNED_ENVIRONMENT,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return Path(result.stdout.strip()).resolve()


def _repository_opt_in_boundary(repo: Path, explicit_branch: str | None) -> tuple[bool, str | None]:
    """Check protected policy + local origin without consulting the service."""

    try:
        branch = derive_target_branch(repo, explicit_branch)
        policy = policy_from_protected_branch(repo, branch)
        if policy is None:
            return False, branch
        validate_policy(policy)
        if branch not in policy["target_branches"]:
            return False, branch
        git = Path(os.environ.get("AGENTIC_GIT_EXECUTABLE", ""))
        if not git.is_absolute():
            return False, branch
        result = subprocess.run(
            [str(git), "-C", str(repo), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
        env=_PINNED_ENVIRONMENT,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return False, branch
        expected = normalize_remote(str(policy["repository"]["canonical_remote"]))
        return normalize_remote(result.stdout.strip()) == expected, branch
    except Exception:
        return False, explicit_branch


def _normalized_relative_path(repo: Path, cwd: Path, raw: object) -> str:
    if not isinstance(raw, str) or not raw or raw != raw.strip() or "\x00" in raw:
        raise PreWriteError("write target is missing or malformed")
    candidate = Path(raw)
    absolute = candidate if candidate.is_absolute() else cwd / candidate
    resolved = absolute.resolve(strict=False)
    try:
        relative = resolved.relative_to(repo)
    except ValueError as exc:
        raise PreWriteError("write target is outside the governed repository") from exc
    if not relative.parts:
        raise PreWriteError("write target must be a concrete repository path")
    if relative.parts[0] == ".git":
        raise PreWriteError("Git administrative state is never a governed source write target")
    return relative.as_posix()


def _patch_paths(repo: Path, cwd: Path, command: object) -> list[str]:
    if not isinstance(command, str) or not command:
        raise PreWriteError("apply_patch input is missing")
    paths: set[str] = set()
    for line in command.splitlines():
        for prefix in _PATCH_PATH_PREFIXES:
            if line.startswith(prefix):
                paths.add(_normalized_relative_path(repo, cwd, line[len(prefix) :]))
                break
    if not paths:
        raise PreWriteError("apply_patch did not expose any concrete repository path")
    return sorted(paths)


def _intrinsic_read_allowed(
    tool_name: str, tool_input: Mapping[str, Any], repo: Path, cwd: Path
) -> bool:
    if tool_name == "update_plan":
        return True
    if tool_name in {"Read", "view_image"}:
        raw_path = tool_input.get("file_path", tool_input.get("path"))
        _normalized_relative_path(repo, cwd, raw_path)
        return True
    if tool_name in {"Glob", "Grep"}:
        raw_root = tool_input.get("path", ".")
        if raw_root != ".":
            _normalized_relative_path(repo, cwd, raw_root)
        if tool_name == "Glob":
            pattern = tool_input.get("pattern")
            if not isinstance(pattern, str) or not pattern or "\x00" in pattern:
                raise PreWriteError("glob pattern is malformed")
            pattern_path = Path(pattern)
            if pattern_path.is_absolute() or ".." in pattern_path.parts:
                raise PreWriteError("glob pattern escapes the governed repository")
        return True
    return False


def _normalized_binding_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise PreWriteError(f"active binding field {field} is malformed")
    return value


def _load_active_binding(repo: Path, environ: Mapping[str, str]) -> ActiveBinding | None:
    raw_path = environ.get(ACTIVE_BINDING_FILE_ENV, "")
    if not raw_path:
        return None
    if raw_path != raw_path.strip():
        raise PreWriteError(f"{ACTIVE_BINDING_FILE_ENV} is malformed")
    decoded = load_secret_json_file(Path(raw_path), label="active governance binding")
    if (
        set(decoded) != ACTIVE_BINDING_RECEIPT_FIELDS
        or decoded.get("schema_version") != ACTIVE_BINDING_SCHEMA_VERSION
    ):
        raise PreWriteError("active governance binding has an unexpected schema")
    repository_root = Path(
        _normalized_binding_string(decoded.get("repository_root"), "repository_root")
    )
    if not repository_root.is_absolute():
        raise PreWriteError("active binding repository_root must be absolute")
    repository_root = repository_root.resolve()
    if repository_root != repo:
        return None
    policy_commit = _normalized_binding_string(decoded.get("policy_commit"), "policy_commit")
    policy_hash = _normalized_binding_string(decoded.get("policy_hash"), "policy_hash")
    adapter_sha256 = _normalized_binding_string(decoded.get("adapter_sha256"), "adapter_sha256")
    if not _FULL_SHA.fullmatch(policy_commit):
        raise PreWriteError("active binding policy_commit is malformed")
    if not _SHA256.fullmatch(policy_hash) or not _SHA256.fullmatch(adapter_sha256):
        raise PreWriteError("active binding content hash is malformed")
    binding_sha256 = _normalized_binding_string(
        decoded.get("active_binding_sha256"), "active_binding_sha256"
    )
    if (
        not _SHA256.fullmatch(binding_sha256)
        or active_binding_sha256(decoded) != binding_sha256
    ):
        raise PreWriteError("active binding receipt does not cover its host binding")
    if (
        decoded.get("active_binding_signature_algorithm")
        != ACTIVE_BINDING_SIGNATURE_ALGORITHM
        or decoded.get("active_binding_status") != "active"
    ):
        raise PreWriteError("active binding receipt algorithm or state is invalid")
    expires_at = _normalized_binding_string(
        decoded.get("active_binding_expires_at"), "active_binding_expires_at"
    )
    try:
        parsed_expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PreWriteError("active binding receipt expiry is malformed") from exc
    if (
        parsed_expiry.tzinfo is None
        or parsed_expiry.utcoffset() is None
        or datetime.now(timezone.utc) >= parsed_expiry.astimezone(timezone.utc)
    ):
        raise PreWriteError("active binding receipt is expired")
    git_executable = Path(
        _normalized_binding_string(decoded.get("git_executable"), "git_executable")
    )
    git_sha256 = _normalized_binding_string(decoded.get("git_sha256"), "git_sha256")
    if not git_executable.is_absolute() or not _SHA256.fullmatch(git_sha256):
        raise PreWriteError("active binding Git executable is malformed")
    raw_tools = decoded.get("allowed_read_tools")
    if not isinstance(raw_tools, list) or not all(
        isinstance(item, str) and item in _INTRINSIC_READ_TOOLS for item in raw_tools
    ):
        raise PreWriteError("active binding allowed_read_tools is malformed")
    if len(set(raw_tools)) != len(raw_tools):
        raise PreWriteError("active binding allowed_read_tools contains duplicates")
    adapter_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if adapter_hash != adapter_sha256:
        raise PreWriteError("active governance adapter no longer matches its pinned hash")
    return ActiveBinding(
        repository_root=repository_root,
        organization_id=_normalized_binding_string(
            decoded.get("organization_id"), "organization_id"
        ),
        project_id=_normalized_binding_string(decoded.get("project_id"), "project_id"),
        canonical_remote=normalize_remote(
            _normalized_binding_string(decoded.get("canonical_remote"), "canonical_remote")
        ),
        git_host_repository_id=_normalized_binding_string(
            decoded.get("git_host_repository_id"), "git_host_repository_id"
        ),
        target_branch=_normalized_binding_string(decoded.get("target_branch"), "target_branch"),
        policy_version=_normalized_binding_string(decoded.get("policy_version"), "policy_version"),
        policy_commit=policy_commit,
        policy_hash=policy_hash,
        service_identity=_normalized_binding_string(
            decoded.get("service_identity"), "service_identity"
        ),
        adapter_sha256=adapter_sha256,
        git_executable=git_executable,
        git_sha256=git_sha256,
        allowed_read_tools=frozenset(raw_tools),
        active_binding_id=_normalized_binding_string(
            decoded.get("active_binding_id"), "active_binding_id"
        ),
        active_binding_sha256=binding_sha256,
        active_binding_signature_algorithm=ACTIVE_BINDING_SIGNATURE_ALGORITHM,
        active_binding_signing_key_id=_normalized_binding_string(
            decoded.get("active_binding_signing_key_id"),
            "active_binding_signing_key_id",
        ),
        active_binding_signature=_normalized_binding_string(
            decoded.get("active_binding_signature"), "active_binding_signature"
        ),
        active_binding_registered_at=_normalized_binding_string(
            decoded.get("active_binding_registered_at"),
            "active_binding_registered_at",
        ),
        active_binding_expires_at=expires_at,
        active_binding_status="active",
        bound_agent_principal_id=_normalized_binding_string(
            decoded.get("bound_agent_principal_id"), "bound_agent_principal_id"
        ),
        bound_human_principal_id=_normalized_binding_string(
            decoded.get("bound_human_principal_id"), "bound_human_principal_id"
        ),
        bound_delegation_root_id=_normalized_binding_string(
            decoded.get("bound_delegation_root_id"), "bound_delegation_root_id"
        ),
        bound_session_id=_normalized_binding_string(
            decoded.get("bound_session_id"), "bound_session_id"
        ),
        bound_credential_id=_normalized_binding_string(
            decoded.get("bound_credential_id"), "bound_credential_id"
        ),
    )


def _verify_active_binding(repo: Path, binding: ActiveBinding) -> None:
    try:
        require_verified_repo(repo)
        metadata = binding.git_executable.lstat()
        if (
            binding.git_executable.is_symlink()
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_mode & 0o022
            or metadata.st_nlink != 1
        ):
            raise PreWriteError("bound Git executable is not trusted")
        with binding.git_executable.open("rb") as handle:
            observed_git_sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
        if observed_git_sha256 != binding.git_sha256:
            raise PreWriteError("bound Git executable changed after activation")
        policy = policy_from_protected_branch(repo, binding.target_branch)
        if policy is None:
            raise PreWriteError("protected policy disappeared after activation")
        validate_policy(policy)
        result = subprocess.run(
            [
                str(binding.git_executable),
                "-C",
                str(repo),
                "rev-parse",
                binding.target_branch,
            ],
            capture_output=True,
            text=True,
            check=False,
        env=_PINNED_ENVIRONMENT,
        )
        if result.returncode != 0 or result.stdout.strip().lower() != binding.policy_commit:
            raise PreWriteError("protected policy commit moved after activation")
        remote = subprocess.run(
            [
                str(binding.git_executable),
                "-C",
                str(repo),
                "remote",
                "get-url",
                "origin",
            ],
            capture_output=True,
            text=True,
            check=False,
        env=_PINNED_ENVIRONMENT,
        )
        if (
            remote.returncode != 0
            or normalize_remote(remote.stdout.strip()) != binding.canonical_remote
        ):
            raise PreWriteError("canonical origin changed after activation")
        expected = {
            "project_id": binding.project_id,
            "service_identity": binding.service_identity,
            "canonical_remote": binding.canonical_remote,
            "git_host_repository_id": binding.git_host_repository_id,
            "target_branch": binding.target_branch,
            "policy_version": binding.policy_version,
            "policy_commit": binding.policy_commit,
            "policy_hash": binding.policy_hash,
        }
        actual = {
            "project_id": str(policy.get("project_id", "")),
            "service_identity": str(policy.get("service_identity", "")),
            "canonical_remote": normalize_remote(
                str(policy.get("repository", {}).get("canonical_remote", ""))
            ),
            "git_host_repository_id": str(
                policy.get("repository", {}).get("git_host_repository_id", "")
            ),
            "target_branch": binding.target_branch,
            "policy_version": str(policy.get("policy_version", "")),
            "policy_commit": result.stdout.strip().lower(),
            "policy_hash": policy_content_hash(policy),
        }
        if actual != expected or binding.target_branch not in policy.get("target_branches", []):
            raise PreWriteError("protected policy no longer matches the active binding")
        require_verified_repo(repo)
    except PreWriteError:
        raise
    except VerifiedContextError as exc:
        raise PreWriteError("verified repository changed after activation") from exc
    except Exception as exc:
        raise PreWriteError("active repository binding could not be revalidated") from exc


def _write_context(environ: Mapping[str, str]) -> WriteContext:
    session_id = environ.get(SESSION_ENV, "")
    task_id = environ.get(TASK_ENV, "")
    raw_token = environ.get(FENCING_TOKEN_ENV, "")
    if not session_id or session_id != session_id.strip():
        raise PreWriteError(f"{SESSION_ENV} is required for an active governed workspace")
    if not task_id or task_id != task_id.strip():
        raise PreWriteError(f"{TASK_ENV} is required for an active governed workspace")
    try:
        fencing_token = int(raw_token)
    except (TypeError, ValueError) as exc:
        raise PreWriteError(
            f"{FENCING_TOKEN_ENV} must be the current positive fencing token"
        ) from exc
    if fencing_token <= 0 or str(fencing_token) != raw_token:
        raise PreWriteError(f"{FENCING_TOKEN_ENV} must be the current positive fencing token")
    return WriteContext(session_id=session_id, task_id=task_id, fencing_token=fencing_token)


def _tool_paths(
    payload: Mapping[str, Any], repo: Path, cwd: Path, binding: ActiveBinding
) -> list[str] | None:
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping):
        raise PreWriteError("tool input is not an object")
    if tool_name == "apply_patch":
        return _patch_paths(repo, cwd, tool_input.get("command"))
    if tool_name in {"Edit", "Write", "MultiEdit", "NotebookEdit"}:
        return [_normalized_relative_path(repo, cwd, tool_input.get("file_path"))]
    if tool_name == "Bash":
        raise PreWriteError("active governance blocks every shell execution path")
    if isinstance(tool_name, str) and tool_name in binding.allowed_read_tools:
        if _intrinsic_read_allowed(tool_name, tool_input, repo, cwd):
            return None
        raise PreWriteError("read tool input is not confined to the governed repository")
    raise PreWriteError("tool is not permitted by the active proposer profile")


def evaluate_prewrite(
    payload: Mapping[str, Any],
    *,
    environ: Mapping[str, str],
    activator: Activator = activate_remote,
    opt_in_probe: OptInProbe = _repository_opt_in_boundary,
    binding_loader: BindingLoader = _load_active_binding,
    binding_verifier: BindingVerifier = _verify_active_binding,
) -> Mapping[str, Any] | None:
    """Return a runtime hook response, or ``None`` for an allowed/no-op call."""

    raw_cwd = payload.get("cwd")
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return None
    cwd = Path(raw_cwd).resolve()
    raw_git = environ.get("AGENTIC_GIT_EXECUTABLE", "")
    git = Path(raw_git)
    if not git.is_absolute():
        if environ.get(ACTIVE_BINDING_FILE_ENV):
            return _deny("governed write denied: profile-bound Git is unavailable")
        return None
    repo = _git_root(cwd, git)
    if repo is None:
        if environ.get(ACTIVE_BINDING_FILE_ENV):
            return _deny("governed write denied: active repository root is unavailable")
        return None

    try:
        binding = binding_loader(repo, environ)
    except (GovernanceClientError, PreWriteError) as exc:
        return _deny(f"governed write denied: {exc}")
    except Exception as exc:
        return _deny(f"governed write denied: {type(exc).__name__}")
    if binding is None:
        opted_in, branch = opt_in_probe(repo, environ.get(TARGET_BRANCH_ENV))
        if not opted_in:
            return None
        return _deny(
            f"governed write denied: {ACTIVE_BINDING_FILE_ENV} is required after repository opt-in"
        )
    if binding.git_executable != git:
        return _deny("governed write denied: profile-bound Git differs from active binding")
    branch = binding.target_branch
    try:
        binding_verifier(repo, binding)
    except PreWriteError as exc:
        return _deny(f"governed write denied: {exc}")

    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if isinstance(tool_name, str) and tool_name in binding.allowed_read_tools:
        if isinstance(tool_input, Mapping):
            try:
                if _intrinsic_read_allowed(tool_name, tool_input, repo, cwd):
                    return None
            except (PreWriteError, ValueError):
                pass
        return _deny("governed write denied: read tool input is outside the active repository")
    try:
        active = activator(repo, branch)
    except GovernanceClientError as exc:
        return _deny(f"governed write denied: {exc.code}")
    except RemoteCoordinationError as exc:
        return _deny(f"governed write denied: {exc.code}")
    except Exception as exc:
        return _deny(f"governed write denied: {type(exc).__name__}")

    try:
        paths = _tool_paths(payload, repo, cwd, binding)
        if paths is None:
            return None
        context = _write_context(environ)
        if context.session_id != binding.bound_session_id:
            raise PreWriteError(
                "active binding belongs to another authenticated governance session"
            )
        tool_use_id = payload.get("tool_use_id")
        if not isinstance(tool_use_id, str) or not tool_use_id:
            raise PreWriteError("tool invocation has no stable identifier")
        request_fingerprint = hashlib.sha256(
            f"{context.session_id}\x00{tool_use_id}".encode("utf-8")
        ).hexdigest()
        request_id = f"prewrite:{request_fingerprint}"
        require_verified_repo(repo)
        result = active.backend.authorize_write(
            {
                "session_id": context.session_id,
                "task_id": context.task_id,
                "fencing_token": context.fencing_token,
                "paths": paths,
                "request_id": request_id,
                "idempotency_key": request_id,
                "active_binding_id": binding.active_binding_id,
                "active_binding_sha256": binding.active_binding_sha256,
                "active_binding_signature_algorithm": (
                    binding.active_binding_signature_algorithm
                ),
                "active_binding_signing_key_id": binding.active_binding_signing_key_id,
                "active_binding_signature": binding.active_binding_signature,
            }
        )
        if not isinstance(result, Mapping) or result.get("ok") is not True:
            code = "authorization_rejected"
            if isinstance(result, Mapping) and isinstance(result.get("error"), Mapping):
                candidate = result["error"].get("code")
                if isinstance(candidate, str) and candidate:
                    code = candidate
            raise PreWriteError(f"service rejected write authorization ({code})")
        if result.get("authorized") is not True:
            raise PreWriteError("service did not grant write authorization")
    except (GovernanceClientError, RemoteCoordinationError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        return _deny(f"governed write denied: {code}")
    except PreWriteError as exc:
        return _deny(f"governed write denied: {exc}")
    except Exception as exc:
        return _deny(f"governed write denied: {type(exc).__name__}")
    return None


def main() -> int:
    try:
        decoded = json.load(sys.stdin)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        json.dump(_deny("governed write denied: hook input is invalid"), sys.stdout)
        sys.stdout.write("\n")
        return 0
    if not isinstance(decoded, Mapping):
        result: Mapping[str, Any] | None = _deny("governed write denied: hook input is invalid")
    else:
        result = evaluate_prewrite(decoded, environ=os.environ)
    if result is not None:
        json.dump(result, sys.stdout, sort_keys=True, separators=(",", ":"))
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the console command
    raise SystemExit(main())


__all__ = [
    "ACTIVE_BINDING_FILE_ENV",
    "ActiveBinding",
    "FENCING_TOKEN_ENV",
    "SESSION_ENV",
    "TARGET_BRANCH_ENV",
    "TASK_ENV",
    "evaluate_prewrite",
    "main",
]
