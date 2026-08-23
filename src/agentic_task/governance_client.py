"""Fail-closed bootstrap and input helpers for the remote governance CLI.

Nothing in this module can enroll a repository from process-wide
configuration.  The endpoint and bearer credential are consulted only from
the lazy registration callback passed to :func:`discover_activation`; that
callback is unreachable until a schema-valid protected-branch policy and the
local ``origin`` agree.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from typing import Any, Callable, Mapping

from agentic_task.backend import CoordinationBackend, PROTOCOL_VERSION
from agentic_task.governance_policy import ActivationResult, discover_activation
from agentic_task.remote import BearerCredential, RemoteCoordinationBackend


ENDPOINT_ENV = "AGENTIC_GOVERNANCE_URL"
TOKEN_FILE_ENV = "AGENTIC_GOVERNANCE_TOKEN_FILE"
MAX_JSON_INPUT_BYTES = 1_048_576
MAX_SECRET_BYTES = 65_536

# Subprocess queries must not consult the caller-controlled $PATH; the
# sanitized launcher is not guaranteed to be the only invocation path.
_PINNED_ENVIRONMENT = {"PATH": "/usr/local/bin:/usr/bin:/bin"}

_SHA_RE = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "api_token",
        "apikey",
        "access_token",
        "authorization",
        "chain_of_thought",
        "conversation",
        "credential",
        "credential_secret",
        "credentials",
        "environment_dump",
        "password",
        "private_key",
        "private_reasoning",
        "prompt",
        "prompts",
        "raw_environment",
        "reasoning",
        "secret",
        "token",
        "transcript",
        "transcripts",
    }
)


class GovernanceClientError(RuntimeError):
    """A safe, machine-readable CLI bootstrap or input error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})

    def as_dict(self) -> Mapping[str, Any]:
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
                "details": dict(self.details),
            },
            "protocol_version": PROTOCOL_VERSION,
        }


@dataclass(frozen=True, slots=True)
class ActivatedRemote:
    backend: CoordinationBackend
    policy: Mapping[str, Any]
    target_branch: str


BackendFactory = Callable[[str, Callable[[], BearerCredential]], CoordinationBackend]


@dataclass(frozen=True, slots=True)
class CredentialFileProvider:
    """Reload an owner-only bearer file so constitutional rotation needs no restart."""

    path: Path
    now: Callable[[], float] = time.time

    def get_credential(self) -> BearerCredential:
        token = load_secret_text_file(self.path, label="governance bearer credential")
        return decode_bearer_credential(token, now=self.now)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        env=_PINNED_ENVIRONMENT,
    )
    if result.returncode != 0:
        raise GovernanceClientError(
            "git_query_failed",
            "repository metadata could not be resolved",
            details={"operation": args[0] if args else "git"},
        )
    return result.stdout.strip()


def derive_target_branch(repo: Path, explicit: str | None) -> str:
    """Return an explicit target or the configured ``origin/HEAD`` branch.

    The current checkout is intentionally not a fallback: a feature branch is
    not evidence that it is a protected target branch.
    """

    if explicit is not None:
        value = explicit.strip()
        if not value or value != explicit:
            raise GovernanceClientError(
                "invalid_target_branch", "target branch must be a normalized name"
            )
        result = subprocess.run(
            ["git", "check-ref-format", "--branch", value],
            capture_output=True,
            text=True,
            check=False,
        env=_PINNED_ENVIRONMENT,
        )
        if result.returncode != 0:
            raise GovernanceClientError(
                "invalid_target_branch", "target branch is not a valid Git branch name"
            )
        return value

    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "symbolic-ref",
            "--quiet",
            "--short",
            "refs/remotes/origin/HEAD",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=_PINNED_ENVIRONMENT,
    )
    symbolic = result.stdout.strip() if result.returncode == 0 else ""
    prefix = "origin/"
    if not symbolic.startswith(prefix) or len(symbolic) == len(prefix):
        raise GovernanceClientError(
            "target_branch_required",
            "--target-branch is required when origin/HEAD is not configured",
        )
    return symbolic[len(prefix) :]


def decode_bearer_credential(
    token: str,
    *,
    now: Callable[[], float] = time.time,
) -> BearerCredential:
    """Decode only the untrusted ``exp`` hint used by the HTTPS transport.

    Authenticity, project scope, roles and session binding remain exclusively
    service-side concerns.  The signature and all other payload claims are
    deliberately ignored here.
    """

    try:
        prefix, body, signature = token.split(".")
        if prefix != "agv1" or not body or not signature:
            raise ValueError
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError
        expires_at = payload.get("exp")
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            raise ValueError
        expiry = float(expires_at)
        if not math.isfinite(expiry):
            raise ValueError
    except Exception as exc:
        raise GovernanceClientError(
            "credential_unavailable", "governance bearer credential is malformed"
        ) from exc
    if not token or any(character in token for character in "\r\n"):
        raise GovernanceClientError(
            "credential_unavailable", "governance bearer credential is malformed"
        )
    if expiry <= now():
        raise GovernanceClientError(
            "credential_unavailable", "governance bearer credential has expired"
        )
    return BearerCredential(token=token, expires_at=expiry)


def activate_remote(
    repo: Path,
    target_branch: str | None,
    *,
    environ: Mapping[str, str] | None = None,
    backend_factory: BackendFactory = RemoteCoordinationBackend,
    now: Callable[[], float] = time.time,
) -> ActivatedRemote:
    """Activate the authoritative remote backend for one opted-in repository.

    Environment access and authenticated network negotiation happen inside the
    registration callback only.  Missing, invalid, or copied policies therefore
    remain inert even when endpoint/token variables are globally installed.
    """

    repository = repo.resolve()
    branch = derive_target_branch(repository, target_branch)
    environment = os.environ if environ is None else environ
    backend: CoordinationBackend | None = None

    def registration_lookup(project_id: str) -> Mapping[str, Any] | None:
        nonlocal backend
        endpoint = environment.get(ENDPOINT_ENV, "").strip()
        raw_token_path = environment.get(TOKEN_FILE_ENV, "")
        if not endpoint:
            raise GovernanceClientError(
                "remote_configuration_error",
                f"{ENDPOINT_ENV} is required for an opted-in repository",
            )
        if not raw_token_path or raw_token_path != raw_token_path.strip():
            raise GovernanceClientError(
                "credential_unavailable",
                f"{TOKEN_FILE_ENV} is required for an opted-in repository",
            )
        provider = CredentialFileProvider(Path(raw_token_path), now=now)
        # Fail locally before constructing any network transport, while still
        # passing the reloadable provider through for later credential rotation.
        provider.get_credential()
        candidate = backend_factory(endpoint, provider.get_credential)
        capabilities = candidate.capabilities()
        registration = capabilities.get("registration")
        if registration is None:
            return None
        if not isinstance(registration, Mapping):
            raise GovernanceClientError(
                "invalid_remote_response",
                "coordination capabilities contain an invalid registration",
            )
        if registration.get("project_id") != project_id:
            # ``discover_activation`` reports the exact binding mismatch.
            backend = candidate
            return dict(registration)
        backend = candidate
        return dict(registration)

    result: ActivationResult = discover_activation(repository, branch, registration_lookup)
    if not result.active or result.policy is None or backend is None:
        raise GovernanceClientError(
            f"governance_{result.state.value}",
            result.diagnostic,
            details={"target_branch": branch},
        )
    return ActivatedRemote(backend=backend, policy=dict(result.policy), target_branch=branch)


def full_sha(repo: Path, ref: str) -> str:
    value = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").lower()
    if not _SHA_RE.fullmatch(value):
        raise GovernanceClientError("invalid_sha", "Git did not resolve a full commit SHA")
    return value


def changed_paths(repo: Path, base_sha: str, head_sha: str) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", "-z", base_sha, head_sha, "--"],
        capture_output=True,
        check=False,
        env=_PINNED_ENVIRONMENT,
    )
    if result.returncode != 0:
        raise GovernanceClientError("git_query_failed", "changed paths could not be resolved")
    try:
        paths = [item.decode("utf-8") for item in result.stdout.split(b"\0") if item]
    except UnicodeDecodeError as exc:
        raise GovernanceClientError("invalid_path", "changed paths must be valid UTF-8") from exc
    return sorted(set(paths))


def _sensitive_key(value: Any) -> str | None:
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key).strip().lower().replace("-", "_")
            if key in _SENSITIVE_KEYS or key.endswith("_secret") or key.endswith("_password"):
                return key
            found = _sensitive_key(nested)
            if found is not None:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _sensitive_key(nested)
            if found is not None:
                return found
    return None


def load_json_input(
    value: str,
    *,
    label: str,
    expected: type[dict[Any, Any]] | type[list[Any]] | None = None,
) -> Any:
    """Load a bounded JSON literal or an ``@path`` file and reject secrets."""

    if value.startswith("@"):
        path = Path(value[1:])
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise GovernanceClientError(
                "invalid_json_input", f"{label} file could not be read"
            ) from exc
        if size > MAX_JSON_INPUT_BYTES:
            raise GovernanceClientError(
                "json_input_too_large",
                f"{label} exceeds the {MAX_JSON_INPUT_BYTES}-byte limit",
            )
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise GovernanceClientError(
                "invalid_json_input", f"{label} file could not be read as UTF-8"
            ) from exc
        if len(raw.encode("utf-8")) > MAX_JSON_INPUT_BYTES:
            raise GovernanceClientError(
                "json_input_too_large",
                f"{label} exceeds the {MAX_JSON_INPUT_BYTES}-byte limit",
            )
    else:
        if len(value.encode("utf-8")) > MAX_JSON_INPUT_BYTES:
            raise GovernanceClientError(
                "json_input_too_large",
                f"{label} exceeds the {MAX_JSON_INPUT_BYTES}-byte limit",
            )
        raw = value
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GovernanceClientError("invalid_json_input", f"{label} must be valid JSON") from exc
    if expected is not None and not isinstance(decoded, expected):
        noun = "object" if expected is dict else "array"
        raise GovernanceClientError("invalid_json_input", f"{label} must be a JSON {noun}")
    forbidden = _sensitive_key(decoded)
    if forbidden is not None:
        raise GovernanceClientError(
            "sensitive_record_field",
            f"{label} contains a prohibited sensitive field",
            details={"field": forbidden},
        )
    return decoded


def load_secret_json_file(path: Path, *, label: str) -> dict[str, Any]:
    """Read a small owner-only JSON secret file without following symlinks."""

    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise GovernanceClientError(
            "invalid_secret_file", f"{label} file could not be opened safely"
        ) from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077
        ):
            raise GovernanceClientError(
                "insecure_secret_file",
                f"{label} file must be a regular file owned by the current user with mode 0600",
            )
        if metadata.st_size > MAX_JSON_INPUT_BYTES:
            raise GovernanceClientError(
                "json_input_too_large",
                f"{label} exceeds the {MAX_JSON_INPUT_BYTES}-byte limit",
            )
        with os.fdopen(descriptor, encoding="utf-8") as handle:
            descriptor = -1
            decoded = json.load(handle)
    except GovernanceClientError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GovernanceClientError(
            "invalid_secret_file", f"{label} file must contain valid UTF-8 JSON"
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if not isinstance(decoded, dict):
        raise GovernanceClientError(
            "invalid_secret_file", f"{label} file must contain a JSON object"
        )
    return decoded


def _open_owner_only_secret(path: Path, *, label: str) -> tuple[int, os.stat_result]:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise GovernanceClientError(
            "invalid_secret_file", f"{label} file could not be opened safely"
        ) from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077
        ):
            raise GovernanceClientError(
                "insecure_secret_file",
                f"{label} file must be a regular file owned by the current user with mode 0600",
            )
        return descriptor, metadata
    except Exception:
        os.close(descriptor)
        raise


def load_secret_text_file(path: Path, *, label: str) -> str:
    """Read one bounded owner-only text secret without following symlinks."""

    descriptor, metadata = _open_owner_only_secret(path, label=label)
    try:
        if metadata.st_size > MAX_SECRET_BYTES:
            raise GovernanceClientError(
                "secret_file_too_large",
                f"{label} exceeds the {MAX_SECRET_BYTES}-byte limit",
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            raw = handle.read(MAX_SECRET_BYTES + 1)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > MAX_SECRET_BYTES:
        raise GovernanceClientError(
            "secret_file_too_large", f"{label} exceeds the {MAX_SECRET_BYTES}-byte limit"
        )
    normalized = raw.rstrip(b"\r\n")
    if (
        not normalized
        or normalized != normalized.strip()
        or any(character in normalized for character in (b"\r", b"\n", b"\x00"))
    ):
        raise GovernanceClientError(
            "invalid_secret_file", f"{label} file contains invalid secret text"
        )
    try:
        return normalized.decode("ascii")
    except UnicodeDecodeError as exc:
        raise GovernanceClientError(
            "invalid_secret_file", f"{label} file must contain ASCII text"
        ) from exc


def require_new_secret_path(path: Path, *, label: str) -> None:
    """Reject a pre-existing output before a remote credential is minted."""

    try:
        os.lstat(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise GovernanceClientError(
            "invalid_secret_file", f"{label} path could not be inspected safely"
        ) from exc
    else:
        raise GovernanceClientError(
            "secret_file_exists", f"{label} path already exists; choose a new path"
        )
    if not path.parent.is_dir():
        raise GovernanceClientError(
            "invalid_secret_file", f"{label} parent directory does not exist"
        )


def write_new_secret_text_file(path: Path, value: str, *, label: str) -> None:
    """Create one owner-only secret file atomically and never overwrite it."""

    if not value or value != value.strip() or any(character in value for character in "\r\n\x00"):
        raise GovernanceClientError(
            "invalid_secret_value", f"{label} service response is malformed"
        )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise GovernanceClientError(
            "invalid_secret_file", f"{label} file could not be created safely"
        ) from exc
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(value.encode("ascii") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)


__all__ = [
    "ActivatedRemote",
    "ENDPOINT_ENV",
    "GovernanceClientError",
    "MAX_JSON_INPUT_BYTES",
    "MAX_SECRET_BYTES",
    "TOKEN_FILE_ENV",
    "activate_remote",
    "changed_paths",
    "decode_bearer_credential",
    "derive_target_branch",
    "full_sha",
    "load_json_input",
    "load_secret_json_file",
    "load_secret_text_file",
    "require_new_secret_path",
    "write_new_secret_text_file",
]
