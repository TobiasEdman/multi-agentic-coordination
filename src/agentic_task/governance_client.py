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
import secrets
import stat
import time
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from agentic_task.backend import CoordinationBackend, PROTOCOL_VERSION
from agentic_task.governance_git import run_governance_git
from agentic_task.governance_policy import ActivationResult, discover_activation
from agentic_task.remote import BearerCredential, RemoteCoordinationBackend
from agentic_task.verified_context import (
    VerifiedContextError,
    open_verified_directory,
    open_verified_governance_credential_root,
    reject_fd_access_controls,
)
from agentic_task.record_policy import SECRET_IDENTITY_KEYS


ENDPOINT_ENV = "AGENTIC_GOVERNANCE_URL"
TOKEN_FILE_ENV = "AGENTIC_GOVERNANCE_TOKEN_FILE"
CREDENTIAL_ROOT_ENV = "AGENTIC_GOVERNANCE_CREDENTIAL_ROOT"
VERIFIED_ORIGIN_ENV = "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN"
VERIFIED_TOKEN_PATH_ENV = "AGENTIC_VERIFIED_GOVERNANCE_TOKEN_PATH"
MAX_JSON_INPUT_BYTES = 1_048_576
MAX_SECRET_BYTES = 65_536

_SHA_RE = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")
_SENSITIVE_KEYS = SECRET_IDENTITY_KEYS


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
    registration: Mapping[str, Any] | None = None


BackendFactory = Callable[[str, Callable[[], BearerCredential]], CoordinationBackend]


@dataclass(frozen=True, slots=True)
class CredentialFileProvider:
    """Reload an owner-only bearer file so constitutional rotation needs no restart."""

    path: Path
    environment: Mapping[str, str] | None = None
    now: Callable[[], float] = time.time

    def get_credential(self) -> BearerCredential:
        token = load_secret_text_file(
            self.path,
            label="governance bearer credential",
            credential_environment=self.environment,
        )
        return decode_bearer_credential(token, now=self.now)


def _verified_service_configuration(
    environment: Mapping[str, str],
) -> tuple[str, Path]:
    endpoint = environment.get(ENDPOINT_ENV, "")
    verified_origin = environment.get(VERIFIED_ORIGIN_ENV, "")
    raw_token_path = environment.get(TOKEN_FILE_ENV, "")
    verified_token_path = environment.get(VERIFIED_TOKEN_PATH_ENV, "")
    if (
        not endpoint
        or endpoint != verified_origin
        or endpoint != endpoint.strip()
        or not raw_token_path
        or raw_token_path != verified_token_path
        or raw_token_path != raw_token_path.strip()
    ):
        raise GovernanceClientError(
            "remote_configuration_error",
            "verified governance endpoint and credential binding is required",
        )
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or endpoint.rstrip("/") != endpoint
        or parsed.hostname != parsed.hostname.lower()
    ):
        raise GovernanceClientError(
            "remote_configuration_error",
            "verified governance endpoint must be one canonical HTTPS origin",
        )
    try:
        credential_root, root_fd = open_verified_governance_credential_root(environment)
    except (OSError, VerifiedContextError) as exc:
        raise GovernanceClientError(
            "credential_unavailable",
            "verified governance credential root is unavailable",
        ) from exc
    else:
        os.close(root_fd)
    token_path = Path(raw_token_path)
    if (
        not token_path.is_absolute()
        or token_path != Path(os.path.normpath(token_path))
        or token_path.parent != credential_root
        or token_path.name in {"", ".", ".."}
    ):
        raise GovernanceClientError(
            "credential_unavailable",
            "governance bearer credential must be a direct credential-root child",
        )
    return endpoint, token_path


def _git(repo: Path, *args: str) -> str:
    result = run_governance_git(repo, *args)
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
        result = run_governance_git(repo, "check-ref-format", "--branch", value)
        if result.returncode != 0:
            raise GovernanceClientError(
                "invalid_target_branch", "target branch is not a valid Git branch name"
            )
        return value

    result = run_governance_git(
        repo,
        "symbolic-ref",
        "--quiet",
        "--short",
        "refs/remotes/origin/HEAD",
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
    registration_snapshot: Mapping[str, Any] | None = None

    def registration_lookup(project_id: str) -> Mapping[str, Any] | None:
        nonlocal backend, registration_snapshot
        endpoint, token_path = _verified_service_configuration(environment)
        provider = CredentialFileProvider(token_path, environment, now=now)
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
            registration_snapshot = dict(registration)
            return dict(registration)
        backend = candidate
        registration_snapshot = dict(registration)
        return dict(registration)

    result: ActivationResult = discover_activation(repository, branch, registration_lookup)
    if (
        not result.active
        or result.policy is None
        or backend is None
        or registration_snapshot is None
    ):
        raise GovernanceClientError(
            f"governance_{result.state.value}",
            result.diagnostic,
            details={"target_branch": branch},
        )
    return ActivatedRemote(
        backend=backend,
        policy=dict(result.policy),
        target_branch=branch,
        registration=dict(registration_snapshot),
    )


def full_sha(repo: Path, ref: str) -> str:
    value = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").lower()
    if not _SHA_RE.fullmatch(value):
        raise GovernanceClientError("invalid_sha", "Git did not resolve a full commit SHA")
    return value


def changed_paths(repo: Path, base_sha: str, head_sha: str) -> list[str]:
    result = run_governance_git(
        repo,
        "diff",
        "--name-only",
        "-z",
        base_sha,
        head_sha,
        "--",
        text=False,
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
        raw = _read_verified_json_input(Path(value[1:]), label=label)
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


def _read_verified_json_input(path: Path, *, label: str) -> str:
    """Read one immutable owner-controlled JSON file through held descriptors."""

    if (
        not path.is_absolute()
        or path != Path(os.path.normpath(os.fspath(path)))
        or path.name in {"", ".", ".."}
    ):
        raise GovernanceClientError(
            "invalid_json_input",
            f"{label} file path must be absolute and canonical",
        )
    parent_fd = -1
    descriptor = -1
    try:
        parent_fd = open_verified_directory(path.parent, f"{label} input parent")
        parent_marker = os.fstat(parent_fd)
        before = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or stat.S_IMODE(before.st_mode) & 0o022
            or before.st_nlink != 1
        ):
            raise GovernanceClientError(
                "invalid_json_input",
                f"{label} file is not one owner-controlled regular file",
            )
        if before.st_size > MAX_JSON_INPUT_BYTES:
            raise GovernanceClientError(
                "json_input_too_large",
                f"{label} exceeds the {MAX_JSON_INPUT_BYTES}-byte limit",
            )
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise GovernanceClientError(
                "invalid_json_input", f"{label} file changed while it was opened"
            )
        reject_fd_access_controls(descriptor, path)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(65_536, MAX_JSON_INPUT_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_JSON_INPUT_BYTES:
                raise GovernanceClientError(
                    "json_input_too_large",
                    f"{label} exceeds the {MAX_JSON_INPUT_BYTES}-byte limit",
                )
        after = os.fstat(descriptor)
        marker_fields = (
            "st_dev",
            "st_ino",
            "st_mode",
            "st_uid",
            "st_nlink",
            "st_size",
            "st_mtime_ns",
            "st_ctime_ns",
        )
        if any(getattr(opened, field) != getattr(after, field) for field in marker_fields):
            raise GovernanceClientError(
                "invalid_json_input", f"{label} file changed while it was read"
            )
        current_parent_fd = open_verified_directory(path.parent, f"{label} input parent")
        try:
            current_parent = os.fstat(current_parent_fd)
            if (current_parent.st_dev, current_parent.st_ino) != (
                parent_marker.st_dev,
                parent_marker.st_ino,
            ):
                raise GovernanceClientError(
                    "invalid_json_input", f"{label} file parent changed while it was read"
                )
        finally:
            os.close(current_parent_fd)
        try:
            return b"".join(chunks).decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise GovernanceClientError(
                "invalid_json_input", f"{label} file could not be read as UTF-8"
            ) from exc
    except GovernanceClientError:
        raise
    except (OSError, VerifiedContextError) as exc:
        raise GovernanceClientError(
            "invalid_json_input", f"{label} file could not be read safely"
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if parent_fd >= 0:
            os.close(parent_fd)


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


def _credential_child(root: Path, path: Path, *, label: str) -> str:
    if (
        not path.is_absolute()
        or path != Path(os.path.normpath(path))
        or path.parent != root
        or path.name in {"", ".", ".."}
    ):
        raise GovernanceClientError(
            "invalid_secret_file",
            f"{label} must be one direct child of the verified credential root",
        )
    return path.name


def _open_bound_secret(
    path: Path,
    *,
    label: str,
    environment: Mapping[str, str],
) -> tuple[int, os.stat_result]:
    try:
        root, root_fd = open_verified_governance_credential_root(environment)
    except (OSError, VerifiedContextError) as exc:
        raise GovernanceClientError(
            "credential_unavailable",
            "verified governance credential root is unavailable",
        ) from exc
    try:
        name = _credential_child(root, path, label=label)
        before = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        descriptor = os.open(
            name,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_fd,
        )
        try:
            metadata = os.fstat(descriptor)
            if (
                (metadata.st_dev, metadata.st_ino)
                != (before.st_dev, before.st_ino)
                or not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_nlink != 1
            ):
                raise GovernanceClientError(
                    "insecure_secret_file",
                    f"{label} must be an owner-only mode-0600 regular file",
                )
            return descriptor, metadata
        except BaseException:
            os.close(descriptor)
            raise
    except GovernanceClientError:
        raise
    except OSError as exc:
        raise GovernanceClientError(
            "credential_unavailable", f"{label} could not be opened safely"
        ) from exc
    finally:
        os.close(root_fd)


def load_secret_text_file(
    path: Path,
    *,
    label: str,
    credential_environment: Mapping[str, str] | None = None,
) -> str:
    """Read one bounded owner-only text secret without following symlinks."""

    if credential_environment is None:
        descriptor, metadata = _open_owner_only_secret(path, label=label)
    else:
        descriptor, metadata = _open_bound_secret(
            path,
            label=label,
            environment=credential_environment,
        )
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


@dataclass(slots=True)
class PreparedSecretOutput:
    """Retained credential-root authority spanning preflight and remote mutation."""

    root: Path
    path: Path
    name: str
    label: str
    root_fd: int
    root_identity: tuple[int, int]
    closed: bool = False

    def recheck_absent(self) -> None:
        if self.closed:
            raise GovernanceClientError(
                "credential_unavailable", "prepared credential output is closed"
            )
        held = os.fstat(self.root_fd)
        if (
            (held.st_dev, held.st_ino) != self.root_identity
            or held.st_uid != os.geteuid()
            or stat.S_IMODE(held.st_mode) != 0o700
        ):
            raise GovernanceClientError(
                "credential_unavailable", "verified credential root changed"
            )
        try:
            rebound_root, rebound_fd = open_verified_governance_credential_root()
        except (OSError, VerifiedContextError) as exc:
            raise GovernanceClientError(
                "credential_unavailable",
                "verified governance credential root is unavailable",
            ) from exc
        try:
            rebound = os.fstat(rebound_fd)
            if rebound_root != self.root or (rebound.st_dev, rebound.st_ino) != (
                held.st_dev,
                held.st_ino,
            ):
                raise GovernanceClientError(
                    "credential_unavailable",
                    "verified credential root changed before remote mutation",
                )
        finally:
            os.close(rebound_fd)
        try:
            os.stat(self.name, dir_fd=self.root_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise GovernanceClientError(
                "invalid_secret_file",
                f"{self.label} path could not be inspected safely",
            ) from exc
        raise GovernanceClientError(
            "secret_file_exists",
            f"{self.label} path already exists; choose a new path",
        )

    def write(self, value: str) -> None:
        if (
            not value
            or value != value.strip()
            or any(character in value for character in "\r\n\x00")
        ):
            raise GovernanceClientError(
                "invalid_secret_value",
                f"{self.label} service response is malformed",
            )
        try:
            encoded_value = value.encode("ascii") + b"\n"
        except UnicodeEncodeError as exc:
            raise GovernanceClientError(
                "invalid_secret_value",
                f"{self.label} service response must be ASCII",
            ) from exc
        self.recheck_absent()
        temporary = f".{self.name}.{secrets.token_hex(16)}.tmp"
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        descriptor = -1
        published = False
        succeeded = False
        try:
            descriptor = os.open(temporary, flags, 0o600, dir_fd=self.root_fd)
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                handle.write(encoded_value)
                handle.flush()
                os.fsync(handle.fileno())
            self.recheck_absent()
            os.link(
                temporary,
                self.name,
                src_dir_fd=self.root_fd,
                dst_dir_fd=self.root_fd,
                follow_symlinks=False,
            )
            published = True
            os.unlink(temporary, dir_fd=self.root_fd)
            metadata = os.stat(
                self.name, dir_fd=self.root_fd, follow_symlinks=False
            )
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_nlink != 1
            ):
                raise GovernanceClientError(
                    "invalid_secret_file",
                    f"{self.label} publication is not private",
                )
            os.fsync(self.root_fd)
            succeeded = True
        except GovernanceClientError:
            raise
        except OSError as exc:
            raise GovernanceClientError(
                "invalid_secret_file",
                f"{self.label} file could not be created safely",
            ) from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                os.unlink(temporary, dir_fd=self.root_fd)
            except FileNotFoundError:
                pass
            if published and not succeeded:
                try:
                    os.unlink(self.name, dir_fd=self.root_fd)
                except FileNotFoundError:
                    pass

    def close(self) -> None:
        if not self.closed:
            os.close(self.root_fd)
            self.closed = True


def prepare_new_secret_path(path: Path, *, label: str) -> PreparedSecretOutput:
    """Retain the exact external credential root before a remote side effect."""

    try:
        root, root_fd = open_verified_governance_credential_root()
    except (OSError, VerifiedContextError) as exc:
        raise GovernanceClientError(
            "credential_unavailable",
            "verified governance credential root is unavailable",
        ) from exc
    try:
        name = _credential_child(root, path, label=label)
        marker = os.fstat(root_fd)
        prepared = PreparedSecretOutput(
            root=root,
            path=path,
            name=name,
            label=label,
            root_fd=root_fd,
            root_identity=(marker.st_dev, marker.st_ino),
        )
        prepared.recheck_absent()
        return prepared
    except BaseException:
        os.close(root_fd)
        raise


def require_new_secret_path(path: Path, *, label: str) -> None:
    """Reject a pre-existing output before a remote credential is minted."""

    prepared = prepare_new_secret_path(path, label=label)
    prepared.close()


def write_new_secret_text_file(
    path: Path,
    value: str,
    *,
    label: str,
    prepared: PreparedSecretOutput | None = None,
) -> None:
    """Atomically publish one credential through a retained root descriptor."""

    owns_prepared = prepared is None
    output = prepared or prepare_new_secret_path(path, label=label)
    try:
        if output.path != path or output.label != label:
            raise GovernanceClientError(
                "invalid_secret_file", "prepared credential output does not match"
            )
        output.write(value)
    finally:
        if owns_prepared:
            output.close()


__all__ = [
    "ActivatedRemote",
    "ENDPOINT_ENV",
    "GovernanceClientError",
    "MAX_JSON_INPUT_BYTES",
    "MAX_SECRET_BYTES",
    "PreparedSecretOutput",
    "TOKEN_FILE_ENV",
    "activate_remote",
    "changed_paths",
    "decode_bearer_credential",
    "derive_target_branch",
    "full_sha",
    "load_json_input",
    "load_secret_json_file",
    "load_secret_text_file",
    "prepare_new_secret_path",
    "require_new_secret_path",
    "write_new_secret_text_file",
]
