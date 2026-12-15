"""Redacted evidence capture and verification for the physical two-host pilot.

The governance service remains the authority.  This module only packages
already-issued session binding receipts, local file digests and authenticated
service query results so an agent can verify the task-0019 acceptance run
without copying credentials or relying on a human relay.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
from importlib import resources
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker

from agentic_task.assignment_delivery import (
    AssignmentDeliveryError,
    canonical_intent,
    obligation_id,
)
from agentic_task.governance_client import (
    CredentialFileProvider,
    GovernanceClientError,
    _verified_service_configuration,
)
from agentic_task.remote import RemoteCoordinationBackend


BUNDLE_SCHEMA = "multi-agentic.two-host-acceptance"
BUNDLE_SCHEMA_VERSION = 1
CAPTURE_SCHEMA = "multi-agentic.two-host-capture"
CAPTURE_SCHEMA_VERSION = 1
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_ARTIFACT_BYTES = 128 * 1024 * 1024
MAX_EVENTS = 999
_RELEASE_BOUND_PROJECT = "example-consumer-pilot"
_RELEASE_BOUND_GOVERNANCE_ORIGIN = "https://governance.tailnet.example"

_SHA40 = re.compile(r"[0-9a-f]{40}\Z")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z")
_ZERO_SHA40 = "0" * 40
_ZERO_SHA256 = "0" * 64
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}\Z")
_SAFE_SECRET_METADATA_SUFFIXES = (
    "_id",
    "_ids",
    "_sha256",
    "_hash",
    "_digest",
    "_fingerprint",
    "_expires_at",
    "_signing_key_id",
    "_file",
)
_SAFE_SECRET_METADATA_KEYS = frozenset({"fencing_token"})
_SECRET_KEY_PARTS = frozenset(
    {
        "access_token",
        "api_key",
        "authorization",
        "bearer",
        "credential",
        "governance_token",
        "password",
        "private_key",
        "refresh_token",
        "secret",
        "token",
    }
)
_SECRET_VALUE_PATTERNS = (
    re.compile(r"Bearer\s+", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_])gh[opsu]_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_.-])agv1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
    re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----"),
    re.compile(r"\AeyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\Z"),
)
_SESSION_BINDING_FIELDS = (
    "project_id",
    "clone_id",
    "worktree_id",
    "runtime",
    "model",
    "roles",
    "session_id",
    "credential_id",
    "agent_principal_id",
    "human_principal_id",
    "delegation_root_id",
    "device_id",
    "started_at",
    "status",
    "expires_at",
    "server_time",
)
_STABLE_SESSION_FIELDS = (
    "project_id",
    "clone_id",
    "worktree_id",
    "runtime",
    "model",
    "roles",
    "agent_principal_id",
    "human_principal_id",
    "delegation_root_id",
    "device_id",
)
_INTERRUPTION_KINDS = frozenset(
    {"host_restart", "network_disconnect", "process_kill", "sleep_wake"}
)
_RESULT_EVENT_BY_PURPOSE = {
    "old_review": "review.recorded",
    "stale_authorization": "merge.authorized",
    "stale_target_move": "merge.target_moved",
    "current_review": "review.recorded",
    "fresh_authorization": "merge.authorized",
    "integration": "merge.recorded",
    "monitor": "monitor.healthy",
}
_SERVICE_PURPOSE_BY_LIFECYCLE = {
    "old_review": "primary_review",
    "stale_authorization": "integration",
    "stale_target_move": "integration",
    "current_review": "primary_review",
    "fresh_authorization": "integration",
    "integration": "integration",
    "monitor": "monitor",
}
_OPERATION_BY_PURPOSE = {
    "old_review": "evaluate",
    "stale_authorization": "evaluate",
    "stale_target_move": "record_merge",
    "current_review": "evaluate",
    "fresh_authorization": "evaluate",
    "integration": "record_merge",
    "monitor": "evaluate",
}


class AcceptanceError(RuntimeError):
    """The evidence input could not be read or captured safely."""


@dataclass(frozen=True, slots=True)
class AcceptanceReport:
    """Stable machine-readable outcome from :func:`verify_bundle`."""

    schema_valid: bool
    evidence_consistent: bool
    physical_acceptance: bool
    verdict: str
    blockers: tuple[str, ...]
    bundle_sha256: str | None
    evidence_mode: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _reject_duplicate_keys(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise AcceptanceError(f"JSON contains duplicate key: {key}")
        result[key] = value
    return result


def _read_regular_bytes(path: Path, *, maximum: int) -> tuple[bytes, os.stat_result]:
    candidate = Path(path)
    if candidate.is_symlink():
        raise AcceptanceError(f"evidence path must not be a symlink: {candidate}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(candidate, flags)
    except OSError as exc:
        raise AcceptanceError(f"could not open evidence file {candidate}: {exc}") from exc
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise AcceptanceError(f"evidence path is not a regular file: {candidate}")
        if before.st_size <= 0 or before.st_size > maximum:
            raise AcceptanceError(f"evidence file size is outside 1..{maximum} bytes: {candidate}")
        chunks: list[bytes] = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        after = os.fstat(descriptor)
        if len(data) > maximum:
            raise AcceptanceError(f"evidence file exceeds {maximum} bytes: {candidate}")
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise AcceptanceError(f"evidence file changed while it was read: {candidate}")
        return data, before
    finally:
        os.close(descriptor)


def _decode_json(data: bytes, path: Path) -> dict[str, Any]:
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AcceptanceError(f"invalid UTF-8 JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise AcceptanceError(f"JSON evidence must be an object: {path}")
    _reject_secrets(value)
    return value


def load_json(path: Path, *, maximum: int = MAX_JSON_BYTES) -> dict[str, Any]:
    """Read a bounded, regular UTF-8 JSON object with duplicate-key rejection."""

    data, _ = _read_regular_bytes(Path(path), maximum=maximum)
    return _decode_json(data, Path(path))


def _reject_secrets(value: Any, path: str = "$") -> None:
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key)
            lowered = key.lower()
            safe_metadata = lowered in _SAFE_SECRET_METADATA_KEYS or lowered.endswith(
                _SAFE_SECRET_METADATA_SUFFIXES
            )
            if (
                item is not None
                and not safe_metadata
                and any(part == lowered or part in lowered.split("_") for part in _SECRET_KEY_PARTS)
            ):
                raise AcceptanceError(f"secret-bearing field is forbidden at {path}.{key}")
            _reject_secrets(item, f"{path}.{key}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _reject_secrets(item, f"{path}[{index}]")
        return
    if isinstance(value, str) and any(pattern.search(value) for pattern in _SECRET_VALUE_PATTERNS):
        raise AcceptanceError(f"secret-shaped value is forbidden at {path}")


def _timestamp(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise AcceptanceError(f"{label} must be an RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AcceptanceError(f"{label} must be an RFC3339 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise AcceptanceError(f"{label} must use UTC")
    return parsed


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise AcceptanceError(f"{label} is not a normalized identifier")
    return value


def _full_sha(value: Any, label: str) -> str:
    if not isinstance(value, str) or _SHA40.fullmatch(value) is None or value == _ZERO_SHA40:
        raise AcceptanceError(f"{label} must be a nonzero lowercase 40-hex commit")
    return value


def _sha256(value: Any, label: str) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise AcceptanceError(f"{label} must be a sha256: digest")
    if value.removeprefix("sha256:") == _ZERO_SHA256:
        raise AcceptanceError(f"{label} must not be a zero placeholder")
    return value


def _bytes_evidence(data: bytes, metadata: os.stat_result, label: str) -> dict[str, Any]:
    _identifier(label, "artifact label")
    return {
        "label": label,
        "sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
        "size_bytes": metadata.st_size,
    }


def _file_evidence(path: Path, label: str) -> dict[str, Any]:
    data, metadata = _read_regular_bytes(Path(path), maximum=MAX_ARTIFACT_BYTES)
    return _bytes_evidence(data, metadata, label)


def _json_with_evidence(path: Path, label: str) -> tuple[dict[str, Any], dict[str, Any]]:
    data, metadata = _read_regular_bytes(Path(path), maximum=MAX_JSON_BYTES)
    return _decode_json(data, Path(path)), _bytes_evidence(data, metadata, label)


def _session_binding_value(raw: Mapping[str, Any], label: str) -> dict[str, Any]:
    binding = raw.get("session_binding", raw)
    if not isinstance(binding, dict) or set(_SESSION_BINDING_FIELDS) - set(binding):
        raise AcceptanceError(f"{label} does not contain a complete session_binding receipt")
    if binding.get("schema_version") != "1" or binding.get("status") != "active":
        raise AcceptanceError(f"{label} is not an active session_binding v1 receipt")
    _identifier(binding.get("request_id"), f"{label}.request_id")
    if (
        not isinstance(binding.get("roles"), list)
        or not binding["roles"]
        or len(set(binding["roles"])) != len(binding["roles"])
    ):
        raise AcceptanceError(f"{label}.roles is invalid")
    for field in _STABLE_SESSION_FIELDS:
        if field == "roles":
            if not all(isinstance(item, str) and item for item in binding[field]):
                raise AcceptanceError(f"{label}.roles is invalid")
        elif field == "model":
            if (
                not isinstance(binding[field], str)
                or binding[field] != binding[field].strip()
                or not 1 <= len(binding[field]) <= 200
                or any(ord(character) < 0x20 for character in binding[field])
            ):
                raise AcceptanceError(f"{label}.model is invalid")
        else:
            _identifier(binding[field], f"{label}.{field}")
    _identifier(binding["session_id"], f"{label}.session_id")
    _identifier(binding["credential_id"], f"{label}.credential_id")
    started = _timestamp(binding["started_at"], f"{label}.started_at")
    server = _timestamp(binding["server_time"], f"{label}.server_time")
    expires = _timestamp(binding["expires_at"], f"{label}.expires_at")
    if not started <= server < expires:
        raise AcceptanceError(f"{label} has an invalid session lifetime")
    return {
        field: deepcopy(binding[field])
        for field in ("schema_version", "request_id", *_SESSION_BINDING_FIELDS)
    }


def _https_endpoint(value: Any, label: str) -> str:
    if not isinstance(value, str) or value != value.rstrip("/"):
        raise AcceptanceError(f"{label} requires a normalized HTTPS governance URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise AcceptanceError(f"{label} requires a normalized HTTPS governance URL")
    return value


def _verified_service_backend(
    config: Mapping[str, Any],
    label: str,
    project_id: str,
    backend_factory: Any,
    environ: Mapping[str, str] | None,
) -> Any:
    """Open only the reviewed-release origin and launcher-bound credential."""

    environment = os.environ if environ is None else environ
    configured_endpoint = _https_endpoint(config.get("governance_url"), label)
    if (
        project_id != _RELEASE_BOUND_PROJECT
        or configured_endpoint != _RELEASE_BOUND_GOVERNANCE_ORIGIN
    ):
        raise AcceptanceError("governance origin differs from the reviewed release binding")
    configured_token = config.get("governance_token_file")
    try:
        endpoint, token_path = _verified_service_configuration(environment)
    except GovernanceClientError as exc:
        raise AcceptanceError("verified governance service binding is unavailable") from exc
    if configured_endpoint != endpoint or configured_token != os.fspath(token_path):
        raise AcceptanceError("capture config differs from the verified governance service binding")
    provider = CredentialFileProvider(token_path, environment=environment)
    try:
        provider.get_credential()
    except Exception as exc:
        raise AcceptanceError("governance credential is unavailable") from exc
    return backend_factory(endpoint, provider.get_credential)


def _session_binding(path: Path, label: str) -> tuple[dict[str, Any], dict[str, Any]]:
    raw, evidence = _json_with_evidence(Path(path), label)
    binding = _session_binding_value(raw, label)
    return binding, evidence


def capture_session(
    config: Mapping[str, Any],
    *,
    backend_factory: Any = RemoteCoordinationBackend,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Renew one exact session and return only its safe service binding receipt."""

    _reject_secrets(config)
    expected = {
        "schema",
        "schema_version",
        "governance_url",
        "governance_token_file",
        "project_id",
        "clone_id",
        "worktree_id",
        "runtime",
        "model",
        "roles",
        "session_id",
    }
    if set(config) != expected:
        raise AcceptanceError("session capture config fields differ from the v1 contract")
    if (
        config.get("schema") != "multi-agentic.two-host-session-capture"
        or config.get("schema_version") != 1
    ):
        raise AcceptanceError("session capture schema/version is unsupported")
    binding: dict[str, Any] = {}
    for field in ("project_id", "clone_id", "worktree_id", "runtime", "session_id"):
        binding[field] = _identifier(config.get(field), field)
    model = config.get("model")
    if (
        not isinstance(model, str)
        or model != model.strip()
        or not 1 <= len(model) <= 200
        or any(ord(character) < 0x20 for character in model)
    ):
        raise AcceptanceError("model is invalid")
    binding["model"] = model
    roles = config.get("roles")
    if (
        not isinstance(roles, list)
        or not roles
        or len(set(roles)) != len(roles)
        or any(not isinstance(role, str) or _IDENTIFIER.fullmatch(role) is None for role in roles)
    ):
        raise AcceptanceError("roles are invalid")
    binding["roles"] = roles
    request_id = "two-host-session-receipt-" + uuid4().hex
    backend = _verified_service_backend(
        config,
        "session capture",
        binding["project_id"],
        backend_factory,
        environ,
    )
    try:
        response = backend.heartbeat(
            {
                **binding,
                "require_session_binding": True,
                "request_id": request_id,
                "idempotency_key": request_id,
            }
        )
        if not isinstance(response, Mapping) or response.get("ok") is not True:
            raise AcceptanceError("service refused the exact session binding heartbeat")
        _reject_secrets(response)
        receipt = _session_binding_value(response, "captured session")
        if receipt.get("request_id") != request_id:
            raise AcceptanceError("service session receipt has another request ID")
        if any(receipt.get(field) != value for field, value in binding.items()):
            raise AcceptanceError("service session receipt differs from the capture binding")
        return {"ok": True, "session_binding": receipt}
    finally:
        close = getattr(backend, "close", None)
        if callable(close):
            close()


def capture_service(
    config: Mapping[str, Any],
    *,
    backend_factory: Any = RemoteCoordinationBackend,
    environ: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read history and final status from one authenticated service snapshot."""

    _reject_secrets(config)
    expected = {
        "schema",
        "schema_version",
        "governance_url",
        "governance_token_file",
        "project_id",
        "submission_id",
    }
    if set(config) != expected:
        raise AcceptanceError("service capture config fields differ from the v1 contract")
    if (
        config.get("schema") != "multi-agentic.two-host-service-capture"
        or config.get("schema_version") != 1
    ):
        raise AcceptanceError("service capture schema/version is unsupported")
    project_id = _identifier(config.get("project_id"), "project_id")
    submission_id = _identifier(config.get("submission_id"), "submission_id")
    backend = _verified_service_backend(
        config, "service capture", project_id, backend_factory, environ
    )
    try:
        response = backend.acceptance_snapshot(
            {
                "project_id": project_id,
                "submission_id": submission_id,
                "limit": MAX_EVENTS,
            }
        )
        snapshot = response.get("acceptance_snapshot") if isinstance(response, Mapping) else None
        if (
            not isinstance(response, Mapping)
            or response.get("ok") is not True
            or not isinstance(snapshot, Mapping)
            or snapshot.get("schema_version") != "1"
            or snapshot.get("project_id") != project_id
            or snapshot.get("submission_id") != submission_id
        ):
            raise AcceptanceError("authenticated acceptance snapshot failed")
        unsigned_snapshot = deepcopy(dict(snapshot))
        snapshot_sha256 = unsigned_snapshot.pop("snapshot_sha256", None)
        if snapshot_sha256 != _digest(unsigned_snapshot):
            raise AcceptanceError("acceptance snapshot digest differs from its content")
        events = snapshot.get("events")
        if not isinstance(events, list) or len(events) >= MAX_EVENTS:
            raise AcceptanceError("audit history is missing or may be truncated")
        if any(
            not isinstance(event, Mapping) or event.get("project_id") != project_id
            for event in events
        ):
            raise AcceptanceError("audit history contains another project")
        status = snapshot.get("approval_status")
        if (
            not isinstance(status, Mapping)
            or status.get("ok") is not True
            or status.get("submission_id") != submission_id
        ):
            raise AcceptanceError("authenticated approval status query failed")
        audit = {
            "ok": True,
            "schema_version": "1",
            "project_id": project_id,
            "submission_id": submission_id,
            "snapshot_sha256": snapshot_sha256,
            "events": deepcopy(events),
        }
        _reject_secrets(audit)
        _reject_secrets(status)
        return deepcopy(dict(audit)), deepcopy(dict(status))
    finally:
        close = getattr(backend, "close", None)
        if callable(close):
            close()


def _git(repo: Path, *arguments: str) -> str:
    environment = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "HOME": "/nonexistent",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "LANG": "C",
        "LC_ALL": "C",
    }
    try:
        result = subprocess.run(
            ["git", "-C", os.fspath(repo), *arguments],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AcceptanceError(f"git inspection failed for {repo.name}") from exc
    if result.returncode != 0:
        raise AcceptanceError(f"git {' '.join(arguments)} failed for {repo.name}")
    return result.stdout.strip()


def _capture_toolchain(config: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    allowed = {"lock_file", "install_manifest_file", "wheel_file"}
    if set(config) != allowed:
        raise AcceptanceError(
            "toolchain capture requires lock_file, install_manifest_file and wheel_file"
        )
    lock_path = Path(str(config["lock_file"]))
    lock, lock_evidence = _json_with_evidence(lock_path, "toolchain-lock")
    package = lock.get("package")
    if not isinstance(package, Mapping):
        raise AcceptanceError("toolchain lock has no package object")
    reviewed = package.get("reviewed_source")
    wheel = package.get("wheel")
    if not isinstance(reviewed, Mapping) or not isinstance(wheel, Mapping):
        raise AcceptanceError("toolchain lock lacks reviewed source or wheel evidence")
    source_commit = _full_sha(reviewed.get("commit"), "toolchain reviewed source")
    wheel_sha = _sha256("sha256:" + str(wheel.get("sha256", "")), "toolchain wheel")
    version = package.get("version")
    if not isinstance(version, str) or not version:
        raise AcceptanceError("toolchain version is missing")
    evidence = [
        lock_evidence,
        _file_evidence(Path(str(config["install_manifest_file"])), "install-manifest"),
        _file_evidence(Path(str(config["wheel_file"])), "wheel"),
    ]
    if evidence[-1]["sha256"] != wheel_sha:
        raise AcceptanceError("wheel bytes differ from the reviewed toolchain lock")
    return {
        "version": version,
        "source_commit": source_commit,
        "lock_sha256": evidence[0]["sha256"],
        "install_manifest_sha256": evidence[1]["sha256"],
        "wheel_sha256": wheel_sha,
    }, evidence


def capture_host(config: Mapping[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Capture one host without copying logs, receipts, paths or credentials.

    The input paths are local-only.  The output retains their labels, sizes and
    digests, plus the safe fields from two service-issued session receipts.
    """

    _reject_secrets(config)
    expected = {
        "schema",
        "schema_version",
        "evidence_mode",
        "run_id",
        "host_id",
        "provenance_agent_principal_id",
        "repository",
        "toolchain",
        "agents",
        "artifacts",
    }
    if set(config) != expected:
        raise AcceptanceError("capture config fields differ from the v1 contract")
    if config.get("schema") != CAPTURE_SCHEMA or config.get("schema_version") != 1:
        raise AcceptanceError("capture config schema/version is unsupported")
    mode = config.get("evidence_mode")
    if mode not in {"physical", "simulation"}:
        raise AcceptanceError("evidence_mode must be physical or simulation")
    run_id = _identifier(config.get("run_id"), "run_id")
    host_id = _identifier(config.get("host_id"), "host_id")
    provenance_principal = _identifier(
        config.get("provenance_agent_principal_id"), "provenance_agent_principal_id"
    )

    repository = config.get("repository")
    if not isinstance(repository, Mapping) or set(repository) != {
        "path",
        "canonical_remote",
        "candidate_head_sha",
        "initial_target_sha",
        "reviewed_target_sha",
        "current_target_sha",
        "target_branch",
    }:
        raise AcceptanceError("repository capture fields differ from the v1 contract")
    root = Path(str(repository["path"]))
    if root.is_symlink():
        raise AcceptanceError("repository root must not be a symlink")
    try:
        root = root.resolve(strict=True)
    except OSError as exc:
        raise AcceptanceError("repository root does not resolve") from exc
    if not root.is_dir():
        raise AcceptanceError("repository root is not a directory")
    actual_root = Path(_git(root, "rev-parse", "--show-toplevel")).resolve()
    if actual_root != root:
        raise AcceptanceError("repository path must be the exact worktree root")
    remote = repository.get("canonical_remote")
    if not isinstance(remote, str) or _git(root, "remote", "get-url", "origin") != remote:
        raise AcceptanceError("repository origin differs from canonical_remote")
    candidate = _full_sha(repository.get("candidate_head_sha"), "candidate_head_sha")
    initial_target = _full_sha(repository.get("initial_target_sha"), "initial_target_sha")
    reviewed_target = _full_sha(repository.get("reviewed_target_sha"), "reviewed_target_sha")
    current_target = _full_sha(repository.get("current_target_sha"), "current_target_sha")
    if initial_target == reviewed_target:
        raise AcceptanceError("stale-review run requires a real target movement")
    if reviewed_target == current_target:
        raise AcceptanceError("physical run requires a recorded merge target")
    for label, commit in (
        ("candidate", candidate),
        ("initial target", initial_target),
        ("reviewed target", reviewed_target),
        ("current target", current_target),
    ):
        if _git(root, "cat-file", "-t", commit) != "commit":
            raise AcceptanceError(f"{label} is not a local commit object")
    observed_head = _git(root, "rev-parse", "HEAD")
    if observed_head != candidate:
        raise AcceptanceError("worktree HEAD must equal the candidate head during capture")

    toolchain = config.get("toolchain")
    if not isinstance(toolchain, Mapping):
        raise AcceptanceError("toolchain capture must be an object")
    toolchain_result, file_evidence = _capture_toolchain(toolchain)

    agents = config.get("agents")
    if not isinstance(agents, list) or not agents:
        raise AcceptanceError("capture requires at least one agent receipt pair")
    captured_agents: list[dict[str, Any]] = []
    projects: set[str] = set()
    recovery_service_times: list[datetime] = []
    for index, pair in enumerate(agents):
        if not isinstance(pair, Mapping) or set(pair) != {
            "initial_session_receipt",
            "recovery_session_receipt",
            "interruption",
        }:
            raise AcceptanceError(f"agents[{index}] differs from the receipt-pair contract")
        initial, initial_file = _session_binding(
            Path(str(pair["initial_session_receipt"])), f"agent-{index}-initial-session"
        )
        recovery, recovery_file = _session_binding(
            Path(str(pair["recovery_session_receipt"])), f"agent-{index}-recovery-session"
        )
        recovery_service_times.append(
            _timestamp(recovery["server_time"], f"agents[{index}].recovery.server_time")
        )
        if any(initial[field] != recovery[field] for field in _STABLE_SESSION_FIELDS):
            raise AcceptanceError(f"agents[{index}] recovery changed constitutional identity")
        if initial["session_id"] == recovery["session_id"]:
            raise AcceptanceError(f"agents[{index}] recovery reused the interrupted session")
        interruption = pair.get("interruption")
        if not isinstance(interruption, Mapping) or set(interruption) != {"kind", "at"}:
            raise AcceptanceError(f"agents[{index}].interruption is invalid")
        if interruption.get("kind") not in _INTERRUPTION_KINDS:
            raise AcceptanceError(f"agents[{index}] interruption kind is unsupported")
        interrupted_at = _timestamp(interruption.get("at"), f"agents[{index}].interruption.at")
        if not _timestamp(initial["started_at"], "initial.started_at") < interrupted_at:
            raise AcceptanceError(f"agents[{index}] interruption predates its initial session")
        if not interrupted_at < _timestamp(recovery["server_time"], "recovery.server_time"):
            raise AcceptanceError(f"agents[{index}] recovery predates its interruption")
        captured_agents.append(
            {
                "agent_principal_id": recovery["agent_principal_id"],
                "human_principal_id": recovery["human_principal_id"],
                "delegation_root_id": recovery["delegation_root_id"],
                "device_id": recovery["device_id"],
                "clone_id": recovery["clone_id"],
                "worktree_id": recovery["worktree_id"],
                "runtime": recovery["runtime"],
                "model": recovery["model"],
                "roles": sorted(recovery["roles"]),
                "initial_session_id": initial["session_id"],
                "initial_credential_id": initial["credential_id"],
                "recovery_session_id": recovery["session_id"],
                "recovery_credential_id": recovery["credential_id"],
                "interruption": {
                    "kind": interruption["kind"],
                    "at": interrupted_at.isoformat().replace("+00:00", "Z"),
                },
            }
        )
        projects.add(str(recovery["project_id"]))
        file_evidence.extend((initial_file, recovery_file))

    humans = {item["human_principal_id"] for item in captured_agents}
    devices = {item["device_id"] for item in captured_agents}
    if len(humans) != 1 or len(devices) != 1 or len(projects) != 1:
        raise AcceptanceError("one host capture must contain one human, device and project")
    if len({item["agent_principal_id"] for item in captured_agents}) != len(captured_agents):
        raise AcceptanceError("agent principal IDs must be unique within a host capture")
    if provenance_principal not in {item["agent_principal_id"] for item in captured_agents}:
        raise AcceptanceError("provenance agent must be declared in the host capture")

    artifacts = config.get("artifacts")
    if not isinstance(artifacts, list):
        raise AcceptanceError("artifacts must be a list")
    labels = {item["label"] for item in file_evidence}
    for index, item in enumerate(artifacts):
        if not isinstance(item, Mapping) or set(item) != {"label", "path"}:
            raise AcceptanceError(f"artifacts[{index}] must contain label and path")
        label = _identifier(item.get("label"), f"artifacts[{index}].label")
        if label in labels:
            raise AcceptanceError(f"duplicate artifact label: {label}")
        labels.add(label)
        file_evidence.append(_file_evidence(Path(str(item["path"])), label))
    required_artifacts = {"watcher-log", "worker-log", "handled-journal"}
    if not required_artifacts <= labels:
        raise AcceptanceError("capture requires watcher-log, worker-log and handled-journal")

    observed_at = now or datetime.now(timezone.utc)
    if observed_at.tzinfo is None:
        raise AcceptanceError("capture clock must be timezone-aware")
    observed_at = observed_at.astimezone(timezone.utc)
    if any(
        observed_at < evidence_time
        for evidence_time in [
            *recovery_service_times,
            *(
                _timestamp(item["interruption"]["at"], "interruption.at")
                for item in captured_agents
            ),
        ]
    ):
        raise AcceptanceError("capture clock predates recovery evidence")
    result: dict[str, Any] = {
        "schema_version": 1,
        "evidence_mode": mode,
        "run_id": run_id,
        "project_id": next(iter(projects)),
        "host_id": host_id,
        "provenance_agent_principal_id": provenance_principal,
        "human_principal_id": next(iter(humans)),
        "device_id": next(iter(devices)),
        "captured_at": observed_at.isoformat().replace("+00:00", "Z"),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "repository": {
            "canonical_remote": remote,
            "candidate_head_sha": candidate,
            "initial_target_sha": initial_target,
            "reviewed_target_sha": reviewed_target,
            "current_target_sha": current_target,
            "target_branch": _identifier(repository.get("target_branch"), "target_branch"),
        },
        "toolchain": toolchain_result,
        "agents": sorted(captured_agents, key=lambda item: item["agent_principal_id"]),
        "artifacts": sorted(file_evidence, key=lambda item: item["label"]),
    }
    result["observation_sha256"] = _digest(result)
    return result


def record_host_provenance(
    config: Mapping[str, Any],
    *,
    backend_factory: Any = RemoteCoordinationBackend,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Record one redacted observation digest under its live recovery session."""

    _reject_secrets(config)
    expected = {
        "schema",
        "schema_version",
        "governance_url",
        "governance_token_file",
        "host_observation_file",
        "agent_principal_id",
    }
    if set(config) != expected:
        raise AcceptanceError("host provenance config fields differ from the v1 contract")
    if (
        config.get("schema") != "multi-agentic.two-host-provenance-capture"
        or config.get("schema_version") != 1
    ):
        raise AcceptanceError("host provenance config schema/version is unsupported")
    principal = _identifier(config.get("agent_principal_id"), "agent_principal_id")
    observation = load_json(Path(str(config.get("host_observation_file"))))
    project_id = _identifier(observation.get("project_id"), "host.project_id")
    unsigned = deepcopy(observation)
    supplied_digest = unsigned.pop("observation_sha256", None)
    if not isinstance(supplied_digest, str) or supplied_digest != _digest(unsigned):
        raise AcceptanceError("host observation digest does not match its canonical content")
    if observation.get("provenance_agent_principal_id") != principal:
        raise AcceptanceError("provenance agent differs from the captured host selection")
    agents = observation.get("agents")
    matches = (
        [
            item
            for item in agents
            if isinstance(agents, list)
            and isinstance(item, Mapping)
            and item.get("agent_principal_id") == principal
        ]
        if isinstance(agents, list)
        else []
    )
    if len(matches) != 1:
        raise AcceptanceError("host observation does not contain the exact provenance agent")
    agent = matches[0]
    request_id = "two-host-provenance-" + uuid4().hex
    backend = _verified_service_backend(
        config, "host provenance capture", project_id, backend_factory, environ
    )
    try:
        response = backend.record_host_evidence(
            {
                "request_id": request_id,
                "idempotency_key": request_id,
                "project_id": project_id,
                "human_principal_id": observation.get("human_principal_id"),
                "agent_principal_id": principal,
                "delegation_root_id": agent.get("delegation_root_id"),
                "session_id": agent.get("recovery_session_id"),
                "credential_id": agent.get("recovery_credential_id"),
                "run_id": observation.get("run_id"),
                "host_id": observation.get("host_id"),
                "observation_sha256": supplied_digest,
                "captured_at": observation.get("captured_at"),
            }
        )
        if not isinstance(response, Mapping) or response.get("ok") is not True:
            raise AcceptanceError("service refused the host evidence record")
        _reject_secrets(response)
        receipt = response.get("host_evidence")
        if not isinstance(receipt, Mapping) or receipt.get("schema_version") != "1":
            raise AcceptanceError("service returned an invalid host evidence receipt")
        expected_receipt = {
            "project_id": project_id,
            "run_id": observation.get("run_id"),
            "host_id": observation.get("host_id"),
            "observation_sha256": supplied_digest,
            "human_principal_id": observation.get("human_principal_id"),
            "agent_principal_id": principal,
            "delegation_root_id": agent.get("delegation_root_id"),
            "device_id": observation.get("device_id"),
            "clone_id": agent.get("clone_id"),
            "worktree_id": agent.get("worktree_id"),
            "runtime": agent.get("runtime"),
            "model": agent.get("model"),
            "session_id": agent.get("recovery_session_id"),
            "credential_id": agent.get("recovery_credential_id"),
            "roles": sorted(agent.get("roles", [])),
        }
        if any(receipt.get(field) != value for field, value in expected_receipt.items()):
            raise AcceptanceError("service host evidence differs from the captured host binding")
        if _timestamp(receipt.get("captured_at"), "receipt.captured_at") != _timestamp(
            observation.get("captured_at"), "host.captured_at"
        ):
            raise AcceptanceError("service host evidence has another capture time")
        _identifier(receipt.get("audit_id"), "host evidence audit_id")
        recorded_at = _timestamp(receipt.get("recorded_at"), "receipt.recorded_at")
        if recorded_at < _timestamp(observation.get("captured_at"), "host.captured_at"):
            raise AcceptanceError("service recorded host evidence before the host capture")
        return {"ok": True, "host_evidence": deepcopy(dict(receipt))}
    finally:
        close = getattr(backend, "close", None)
        if callable(close):
            close()


def _schema() -> dict[str, Any]:
    path = resources.files("agentic_task.resources").joinpath("two-host-acceptance-schema.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _schema_blockers(bundle: Any) -> list[str]:
    errors = sorted(
        Draft202012Validator(_schema(), format_checker=FormatChecker()).iter_errors(bundle),
        key=lambda item: (list(item.absolute_path), item.message),
    )
    return [
        "schema:" + "/".join(str(part) for part in error.absolute_path) + ":" + error.message
        for error in errors
    ]


def seal_bundle(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy with recomputed host, service and whole-bundle digests."""

    result = deepcopy(dict(bundle))
    for host in result.get("hosts", []):
        if isinstance(host, dict):
            host.pop("observation_sha256", None)
            host["observation_sha256"] = _digest(host)
    service = result.get("service")
    if isinstance(service, dict):
        lifecycle = result.get("lifecycle")
        service["snapshot_sha256"] = _digest(
            {
                "schema_version": "1",
                "project_id": result.get("project_id"),
                "submission_id": (
                    lifecycle.get("submission_id") if isinstance(lifecycle, Mapping) else None
                ),
                "events": service.get("events"),
                "approval_status": service.get("approval_status"),
            }
        )
        service.pop("evidence_sha256", None)
        service["evidence_sha256"] = _digest(service)
    result.pop("bundle_sha256", None)
    result["bundle_sha256"] = _digest(result)
    return result


def assemble_bundle(
    manifest: Mapping[str, Any],
    *,
    base_directory: Path,
) -> dict[str, Any]:
    """Assemble a bundle from two captures and authenticated service responses."""

    _reject_secrets(manifest)
    expected = {
        "schema",
        "schema_version",
        "evidence_mode",
        "run_id",
        "project_id",
        "repository",
        "window",
        "host_observation_files",
        "service_audit_file",
        "approval_status_file",
        "history_complete",
        "lifecycle_file",
    }
    if set(manifest) != expected:
        raise AcceptanceError("assembly manifest fields differ from the v1 contract")
    if manifest.get("schema") != BUNDLE_SCHEMA or manifest.get("schema_version") != 1:
        raise AcceptanceError("assembly manifest schema/version is unsupported")
    base = Path(base_directory).resolve(strict=True)

    def source(raw: Any) -> Path:
        value = Path(str(raw))
        candidate = value if value.is_absolute() else base / value
        return candidate

    host_files = manifest.get("host_observation_files")
    if not isinstance(host_files, list) or len(host_files) != 2:
        raise AcceptanceError("assembly requires exactly two host observation files")
    hosts = [load_json(source(item)) for item in host_files]
    for host in hosts:
        unsigned_host = deepcopy(host)
        expected_host_digest = unsigned_host.pop("observation_sha256", None)
        if expected_host_digest != _digest(unsigned_host):
            raise AcceptanceError("incoming host observation digest differs")
    audit_path = source(manifest.get("service_audit_file"))
    status_path = source(manifest.get("approval_status_file"))
    lifecycle_path = source(manifest.get("lifecycle_file"))
    audit, audit_evidence = _json_with_evidence(audit_path, "service-audit")
    status, status_evidence = _json_with_evidence(status_path, "approval-status")
    lifecycle = load_json(lifecycle_path)
    if audit.get("ok") is not True or not isinstance(audit.get("events"), list):
        raise AcceptanceError("service audit export is not a successful audit_query response")
    if status.get("ok") is not True:
        raise AcceptanceError("approval status export is not a successful response")
    if manifest.get("history_complete") is not True:
        raise AcceptanceError("assembly requires an explicitly complete service history")
    if len(audit["events"]) >= 1000:
        raise AcceptanceError("audit export may be truncated; use a narrower fresh pilot project")
    snapshot_content = {
        "schema_version": "1",
        "project_id": manifest.get("project_id"),
        "submission_id": lifecycle.get("submission_id"),
        "events": audit["events"],
        "approval_status": status,
    }
    if audit.get("snapshot_sha256") != _digest(snapshot_content):
        raise AcceptanceError("service audit and status do not share one acceptance snapshot")
    bundle = {
        "$schema": "https://github.com/TobiasEdman/multi-agentic-coordination/blob/main/"
        "src/agentic_task/resources/two-host-acceptance-schema.json",
        "schema": BUNDLE_SCHEMA,
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "evidence_mode": manifest.get("evidence_mode"),
        "run_id": manifest.get("run_id"),
        "project_id": manifest.get("project_id"),
        "repository": deepcopy(manifest.get("repository")),
        "window": deepcopy(manifest.get("window")),
        "hosts": hosts,
        "service": {
            "source": "authenticated-acceptance-snapshot",
            "history_complete": True,
            "snapshot_sha256": audit["snapshot_sha256"],
            "audit_export_sha256": audit_evidence["sha256"],
            "status_export_sha256": status_evidence["sha256"],
            "events": audit["events"],
            "approval_status": status,
        },
        "lifecycle": lifecycle,
    }
    return seal_bundle(bundle)


def _event_index(events: Any, blockers: list[str]) -> dict[str, Mapping[str, Any]]:
    if not isinstance(events, list):
        return {}
    result: dict[str, Mapping[str, Any]] = {}
    prior: datetime | None = None
    for index, event in enumerate(events):
        if not isinstance(event, Mapping):
            blockers.append(f"service_event_{index}_not_object")
            continue
        audit_id = event.get("audit_id")
        if not isinstance(audit_id, str) or not audit_id:
            blockers.append(f"service_event_{index}_missing_audit_id")
            continue
        if audit_id in result:
            blockers.append(f"duplicate_audit_id:{audit_id}")
            continue
        try:
            at = _timestamp(event.get("at"), f"events[{index}].at")
        except AcceptanceError:
            blockers.append(f"invalid_event_timestamp:{audit_id}")
            continue
        if prior is not None and at < prior:
            blockers.append(f"service_events_out_of_order:{audit_id}")
        prior = at
        result[audit_id] = event
    return result


def _referenced_event(
    event_id: Any,
    expected_type: str,
    events: Mapping[str, Mapping[str, Any]],
    blockers: list[str],
    label: str,
) -> Mapping[str, Any] | None:
    event = events.get(str(event_id))
    if event is None:
        blockers.append(f"{label}_event_missing:{event_id}")
        return None
    if event.get("event_type") != expected_type:
        blockers.append(f"{label}_event_type:{event_id}")
        return None
    expected_source = "coordination" if expected_type.startswith("session.") else "governance"
    if event.get("audit_source") != expected_source:
        blockers.append(f"{label}_audit_source:{event_id}")
        return None
    return event


def _details_match(
    event: Mapping[str, Any] | None,
    expected: Mapping[str, Any],
    blockers: list[str],
    label: str,
) -> None:
    if event is None:
        return
    details = event.get("details")
    if not isinstance(details, Mapping) or any(
        details.get(key) != value for key, value in expected.items()
    ):
        blockers.append(f"{label}_details_mismatch:{event.get('audit_id')}")


def _event_actor_matches(
    event: Mapping[str, Any] | None,
    host: Mapping[str, Any],
    agent: Mapping[str, Any],
    session_field: str,
    blockers: list[str],
    label: str,
) -> None:
    if event is None:
        return
    if any(
        event.get(field) != value
        for field, value in {
            "human_principal_id": host.get("human_principal_id"),
            "agent_principal_id": agent.get("agent_principal_id"),
            "session_id": agent.get(session_field),
        }.items()
    ):
        blockers.append(f"{label}_actor_mismatch:{event.get('audit_id')}")


def _verify_consistency(bundle: Mapping[str, Any]) -> list[str]:
    blockers: list[str] = []
    mode = bundle.get("evidence_mode")
    hosts = bundle.get("hosts")
    repository = bundle.get("repository")
    service = bundle.get("service")
    lifecycle = bundle.get("lifecycle")
    if not isinstance(hosts, list) or not isinstance(repository, Mapping):
        return ["bundle_structure_unavailable"]
    if not isinstance(service, Mapping) or not isinstance(lifecycle, Mapping):
        return ["bundle_structure_unavailable"]
    if repository.get("initial_target_sha") == repository.get("reviewed_target_sha"):
        blockers.append("target_movement_required")
    if repository.get("reviewed_target_sha") == repository.get("current_target_sha"):
        blockers.append("merge_target_movement_required")

    expected_bundle_digest = bundle.get("bundle_sha256")
    unsigned_bundle = deepcopy(dict(bundle))
    unsigned_bundle.pop("bundle_sha256", None)
    if expected_bundle_digest != _digest(unsigned_bundle):
        blockers.append("bundle_digest_mismatch")
    service_unsigned = deepcopy(dict(service))
    expected_service_digest = service_unsigned.pop("evidence_sha256", None)
    if expected_service_digest != _digest(service_unsigned):
        blockers.append("service_evidence_digest_mismatch")
    snapshot_content = {
        "schema_version": "1",
        "project_id": bundle.get("project_id"),
        "submission_id": lifecycle.get("submission_id"),
        "events": service.get("events"),
        "approval_status": service.get("approval_status"),
    }
    if service.get("snapshot_sha256") != _digest(snapshot_content):
        blockers.append("service_snapshot_digest_mismatch")

    host_by_id: dict[str, Mapping[str, Any]] = {}
    agent_by_id: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
    shared_toolchain: tuple[Any, ...] | None = None
    for host in hosts:
        if not isinstance(host, Mapping):
            continue
        host_id = str(host.get("host_id"))
        if host_id in host_by_id:
            blockers.append(f"duplicate_host_id:{host_id}")
        host_by_id[host_id] = host
        unsigned = deepcopy(dict(host))
        expected = unsigned.pop("observation_sha256", None)
        if expected != _digest(unsigned):
            blockers.append(f"host_observation_digest_mismatch:{host_id}")
        if (
            host.get("evidence_mode") != mode
            or host.get("run_id") != bundle.get("run_id")
            or host.get("project_id") != bundle.get("project_id")
        ):
            blockers.append(f"host_run_binding_mismatch:{host_id}")
        host_repo = host.get("repository")
        if not isinstance(host_repo, Mapping) or any(
            host_repo.get(field) != repository.get(field)
            for field in (
                "canonical_remote",
                "candidate_head_sha",
                "initial_target_sha",
                "reviewed_target_sha",
                "current_target_sha",
                "target_branch",
            )
        ):
            blockers.append(f"host_repository_binding_mismatch:{host_id}")
        toolchain = host.get("toolchain")
        if isinstance(toolchain, Mapping):
            toolchain_identity = tuple(
                toolchain.get(field)
                for field in ("version", "source_commit", "lock_sha256", "wheel_sha256")
            )
            if shared_toolchain is None:
                shared_toolchain = toolchain_identity
            elif toolchain_identity != shared_toolchain:
                blockers.append(f"host_toolchain_mismatch:{host_id}")
            artifact_by_label = {
                str(item.get("label")): item
                for item in host.get("artifacts", [])
                if isinstance(item, Mapping)
            }
            if len(artifact_by_label) != len(host.get("artifacts", [])):
                blockers.append(f"duplicate_host_artifact_label:{host_id}")
            for field, label in (
                ("lock_sha256", "toolchain-lock"),
                ("install_manifest_sha256", "install-manifest"),
                ("wheel_sha256", "wheel"),
            ):
                artifact = artifact_by_label.get(label)
                if not isinstance(artifact, Mapping) or artifact.get("sha256") != toolchain.get(
                    field
                ):
                    blockers.append(f"host_toolchain_artifact_mismatch:{host_id}:{label}")
        for agent in host.get("agents", []):
            if not isinstance(agent, Mapping):
                continue
            principal = str(agent.get("agent_principal_id"))
            if agent.get("human_principal_id") != host.get("human_principal_id") or agent.get(
                "device_id"
            ) != host.get("device_id"):
                blockers.append(f"agent_host_identity_mismatch:{principal}")
            if agent.get("initial_session_id") == agent.get("recovery_session_id"):
                blockers.append(f"recovery_session_reused:{principal}")
            if principal in agent_by_id:
                blockers.append(f"duplicate_agent_principal_id:{principal}")
            agent_by_id[principal] = (host, agent)

    for host_id, host in host_by_id.items():
        selected = agent_by_id.get(str(host.get("provenance_agent_principal_id")))
        if selected is None or selected[0].get("host_id") != host_id:
            blockers.append(f"host_provenance_agent_selection_mismatch:{host_id}")

    if len({host.get("human_principal_id") for host in hosts if isinstance(host, Mapping)}) != 2:
        blockers.append("two_distinct_humans_required")
    if len({host.get("device_id") for host in hosts if isinstance(host, Mapping)}) != 2:
        blockers.append("two_distinct_devices_required")

    window = bundle.get("window", {})
    try:
        started = _timestamp(window.get("started_at"), "window.started_at")
        completed = _timestamp(window.get("completed_at"), "window.completed_at")
        if not started < completed:
            blockers.append("invalid_run_window")
    except AcceptanceError:
        started = completed = None
        blockers.append("invalid_run_window")
    if completed is not None:
        for host_id, host in host_by_id.items():
            try:
                if _timestamp(host.get("captured_at"), "host.captured_at") < completed:
                    blockers.append(f"host_capture_precedes_run_completion:{host_id}")
            except AcceptanceError:
                blockers.append(f"invalid_host_capture_timestamp:{host_id}")

    events = _event_index(service.get("events"), blockers)
    if len(events) >= MAX_EVENTS:
        blockers.append("service_history_may_be_truncated")
    if service.get("history_complete") is not True:
        blockers.append("service_history_not_complete")
    for event in events.values():
        if event.get("project_id") != bundle.get("project_id"):
            blockers.append(f"event_project_mismatch:{event.get('audit_id')}")
    if started is not None and completed is not None:
        for event in events.values():
            try:
                event_time = _timestamp(event.get("at"), "event.at")
            except AcceptanceError:
                continue
            if (
                event.get("event_type") != "host_evidence.recorded"
                and not started <= event_time <= completed
            ):
                blockers.append(f"event_outside_run_window:{event.get('audit_id')}")

    provenance_actor_by_host: dict[str, str] = {}
    if mode == "physical":
        run_provenance = [
            event
            for event in events.values()
            if event.get("event_type") == "host_evidence.recorded"
            and isinstance(event.get("details"), Mapping)
            and event["details"].get("run_id") == bundle.get("run_id")
        ]
        for host_id, host in host_by_id.items():
            matching = [
                event
                for event in run_provenance
                if event.get("details", {}).get("host_id") == host_id
            ]
            selected_principal = str(host.get("provenance_agent_principal_id"))
            selected_pair = agent_by_id.get(selected_principal)
            if selected_pair is None or selected_pair[0].get("host_id") != host_id:
                continue
            selected_evidence = [
                event for event in matching
                if event.get("agent_principal_id") == selected_principal
            ]
            # Host IDs are caller-supplied labels. A different principal's
            # record must neither claim the label nor hide a valid capture.
            # Retain the mismatch diagnostic when there is only foreign data.
            matching = selected_evidence or matching
            if len(matching) != 1:
                blockers.append(f"host_provenance_event_count:{host_id}:{len(matching)}")
                continue
            event = matching[0]
            if event.get("audit_source") != "governance":
                blockers.append(f"host_provenance_audit_source:{event.get('audit_id')}")
            principal = str(event.get("agent_principal_id"))
            pair = agent_by_id.get(principal)
            if principal != selected_principal or pair is None or pair[0].get("host_id") != host_id:
                blockers.append(f"host_provenance_agent_mismatch:{host_id}")
                continue
            _, agent = pair
            details = event.get("details")
            assert isinstance(details, Mapping)
            expected_details = {
                "run_id": bundle.get("run_id"),
                "host_id": host_id,
                "observation_sha256": host.get("observation_sha256"),
                "delegation_root_id": agent.get("delegation_root_id"),
                "device_id": host.get("device_id"),
                "clone_id": agent.get("clone_id"),
                "worktree_id": agent.get("worktree_id"),
                "runtime": agent.get("runtime"),
                "model": agent.get("model"),
                "roles": sorted(agent.get("roles", [])),
                "credential_id": agent.get("recovery_credential_id"),
            }
            if set(details) != {*expected_details, "captured_at"} or any(
                details.get(field) != value for field, value in expected_details.items()
            ):
                blockers.append(f"host_provenance_details_mismatch:{host_id}")
            if any(
                event.get(field) != value
                for field, value in {
                    "project_id": bundle.get("project_id"),
                    "human_principal_id": host.get("human_principal_id"),
                    "agent_principal_id": principal,
                    "session_id": agent.get("recovery_session_id"),
                }.items()
            ):
                blockers.append(f"host_provenance_actor_mismatch:{host_id}")
            try:
                captured_at = _timestamp(host.get("captured_at"), "host.captured_at")
                if _timestamp(details.get("captured_at"), "provenance.captured_at") != captured_at:
                    blockers.append(f"host_provenance_capture_time_mismatch:{host_id}")
                if _timestamp(event.get("at"), "provenance.at") < captured_at:
                    blockers.append(f"host_provenance_precedes_capture:{host_id}")
            except AcceptanceError:
                blockers.append(f"invalid_host_provenance_timestamp:{host_id}")
            provenance_actor_by_host[host_id] = principal

    status = service.get("approval_status")
    if not isinstance(status, Mapping) or status.get("ok") is not True:
        blockers.append("approval_status_unsuccessful")
        status = {}
    submission_id = lifecycle.get("submission_id")
    if status.get("submission_id") != submission_id:
        blockers.append("submission_status_binding_mismatch")
    if status.get("review_round") != 2:
        blockers.append("terminal_review_round_mismatch")
    if status.get("state") != "closed":
        blockers.append("submission_not_closed")
    if (
        status.get("policy_binding_current") is not True
        or status.get("quorum_satisfied") is not True
        or status.get("blocked_reason") is not None
    ):
        blockers.append("terminal_authority_not_current")
    if any(
        status.get(field) != repository.get(source)
        for field, source in (
            ("head_sha", "candidate_head_sha"),
            ("target_sha", "current_target_sha"),
            ("target_branch", "target_branch"),
        )
    ):
        blockers.append("final_status_repository_mismatch")
    submission_event = _referenced_event(
        lifecycle.get("submission_event"), "submission.created", events, blockers, "submission"
    )
    revision_event = _referenced_event(
        lifecycle.get("revision_event"), "submission.revised", events, blockers, "revision"
    )
    _details_match(
        submission_event,
        {"submission_id": submission_id, "head_sha": repository.get("candidate_head_sha")},
        blockers,
        "submission",
    )
    _details_match(
        revision_event,
        {
            "submission_id": submission_id,
            "head_sha": repository.get("candidate_head_sha"),
            "review_round": 2,
        },
        blockers,
        "revision",
    )
    if submission_event is not None and submission_event.get("project_id") != bundle.get(
        "project_id"
    ):
        blockers.append("submission_project_mismatch")
    if submission_event is not None and not isinstance(
        submission_event.get("agent_principal_id"), str
    ):
        blockers.append("submission_proposer_missing")

    recovery_hosts: set[str] = set()
    recovery_boundary_by_host: dict[str, tuple[datetime, datetime]] = {}
    rebound_delivery_by_host: dict[str, str] = {}
    for recovery in lifecycle.get("host_recoveries", []):
        if not isinstance(recovery, Mapping):
            continue
        host_id = str(recovery.get("host_id"))
        principal = str(recovery.get("agent_principal_id"))
        pair = agent_by_id.get(principal)
        if pair is None or pair[0].get("host_id") != host_id:
            blockers.append(f"recovery_agent_host_mismatch:{host_id}")
            continue
        host, agent = pair
        initial = _referenced_event(
            recovery.get("initial_session_event"),
            "session.started",
            events,
            blockers,
            "initial_session",
        )
        recovered = _referenced_event(
            recovery.get("recovery_session_event"),
            "session.started",
            events,
            blockers,
            "recovery_session",
        )
        rebound = _referenced_event(
            recovery.get("delivery_rebound_event"),
            "delivery.receiver_rebound",
            events,
            blockers,
            "delivery_rebound",
        )
        _event_actor_matches(
            initial, host, agent, "initial_session_id", blockers, "initial_session"
        )
        _event_actor_matches(
            recovered, host, agent, "recovery_session_id", blockers, "recovery_session"
        )
        _event_actor_matches(
            rebound, host, agent, "recovery_session_id", blockers, "delivery_rebound"
        )
        rebound_details = rebound.get("details") if rebound is not None else None
        rebound_delivery_id = (
            rebound_details.get("delivery_id") if isinstance(rebound_details, Mapping) else None
        )
        if not isinstance(rebound_delivery_id, str) or not rebound_delivery_id:
            blockers.append(f"delivery_rebound_missing_delivery_id:{host_id}")
        else:
            rebound_delivery_by_host[host_id] = rebound_delivery_id
        if not isinstance(rebound_details, Mapping) or any(
            rebound_details.get(field) != value
            for field, value in {
                "previous_session_id": agent.get("initial_session_id"),
                "session_id": agent.get("recovery_session_id"),
            }.items()
        ):
            blockers.append(f"delivery_rebound_session_mismatch:{host_id}")
        if initial and recovered:
            try:
                initial_at = _timestamp(initial["at"], "initial.at")
                recovered_at = _timestamp(recovered["at"], "recovered.at")
                interrupted_at = _timestamp(
                    agent.get("interruption", {}).get("at"), "interruption.at"
                )
                rebound_at = _timestamp(rebound["at"], "rebound.at") if rebound else recovered_at
                if not initial_at < interrupted_at < recovered_at <= rebound_at:
                    blockers.append(f"recovery_not_after_initial_session:{host_id}")
                else:
                    recovery_boundary_by_host[host_id] = (recovered_at, rebound_at)
            except AcceptanceError:
                blockers.append(f"invalid_recovery_timestamp:{host_id}")
        recovery_hosts.add(host_id)
    if recovery_hosts != set(host_by_id):
        blockers.append("every_host_requires_recovery_evidence")

    obligations = status.get("assignment_obligations", [])
    assignments = status.get("assignments", [])
    assignment_by_id = {
        str(item.get("assignment_id")): item
        for item in assignments
        if isinstance(item, Mapping) and item.get("assignment_id")
    }
    obligation_by_delivery: dict[str, Mapping[str, Any]] = {}
    goal_sha256 = status.get("goal_sha256")
    expected_goal_digest = (
        goal_sha256.removeprefix("sha256:")
        if isinstance(goal_sha256, str) and _SHA256.fullmatch(goal_sha256)
        else None
    )
    if expected_goal_digest is None:
        blockers.append("terminal_goal_digest_invalid")
    for obligation in obligations:
        if not isinstance(obligation, Mapping) or not isinstance(obligation.get("intent"), Mapping):
            continue
        try:
            normalized_intent = canonical_intent(obligation["intent"])
            if obligation.get("obligation_id") != obligation_id(normalized_intent):
                blockers.append(
                    f"service_obligation_id_mismatch:{normalized_intent.get('assignment_id')}"
                )
        except AssignmentDeliveryError:
            blockers.append(
                f"invalid_service_obligation_intent:{obligation.get('intent', {}).get('assignment_id')}"
            )
        if obligation.get("status") != "resolved":
            blockers.append(
                f"unresolved_service_obligation:{obligation.get('intent', {}).get('assignment_id')}"
            )
        if obligation.get("blocked_reason") is not None:
            blockers.append(
                f"resolved_service_obligation_blocked:{obligation.get('intent', {}).get('assignment_id')}"
            )
        try:
            created_at = _timestamp(obligation.get("created_at"), "obligation.created_at")
            resolved_at = _timestamp(obligation.get("resolved_at"), "obligation.resolved_at")
            if created_at > resolved_at:
                blockers.append(
                    f"invalid_service_obligation_window:{obligation.get('intent', {}).get('assignment_id')}"
                )
        except AcceptanceError:
            blockers.append(
                f"invalid_service_obligation_timestamp:{obligation.get('intent', {}).get('assignment_id')}"
            )
        for delivery_id in obligation.get("delivery_ids", []):
            key = str(delivery_id)
            if key in obligation_by_delivery:
                blockers.append(f"duplicate_service_delivery_obligation:{key}")
            obligation_by_delivery[key] = obligation
    purposes: set[str] = set()
    assignment_hosts: set[str] = set()
    rebound_acceptance_hosts: set[str] = set()
    rebound_acceptance_agents: set[tuple[str, str]] = set()
    review_results: list[Mapping[str, Any]] = []
    result_event_ids_by_purpose: dict[str, set[str]] = {}
    stage_by_purpose: dict[str, tuple[Mapping[str, Any], Mapping[str, Any] | None]] = {}
    stage_bounds: dict[str, tuple[datetime, datetime]] = {}
    seen_assignment_ids: set[str] = set()
    seen_delivery_ids: set[str] = set()
    for item in lifecycle.get("assignments", []):
        if not isinstance(item, Mapping):
            continue
        host_id = str(item.get("host_id"))
        principal = str(item.get("agent_principal_id"))
        assignment_id = str(item.get("assignment_id"))
        delivery_id = str(item.get("delivery_id"))
        purpose = str(item.get("purpose"))
        role = str(item.get("role"))
        stage_key = f"{assignment_id}:{item.get('operation')}"
        if stage_key in seen_assignment_ids:
            blockers.append(f"duplicate_lifecycle_stage:{stage_key}")
        seen_assignment_ids.add(stage_key)
        if delivery_id in seen_delivery_ids:
            blockers.append(f"duplicate_lifecycle_delivery:{delivery_id}")
        seen_delivery_ids.add(delivery_id)
        pair = agent_by_id.get(principal)
        if pair is None or pair[0].get("host_id") != host_id:
            blockers.append(f"assignment_agent_host_mismatch:{assignment_id}")
            continue
        host, agent = pair
        session_field = (
            "initial_session_id"
            if item.get("session_stage") == "initial"
            else "recovery_session_id"
        )
        service_purpose = _SERVICE_PURPOSE_BY_LIFECYCLE.get(purpose)
        if item.get("operation") != _OPERATION_BY_PURPOSE.get(purpose):
            blockers.append(f"assignment_stage_operation_mismatch:{assignment_id}:{purpose}")
        authoritative = assignment_by_id.get(assignment_id)
        if purpose in {"current_review", "fresh_authorization", "integration", "monitor"}:
            identity = authoritative.get("identity") if isinstance(authoritative, Mapping) else None
            expected_target = (
                repository.get("current_target_sha")
                if purpose == "monitor"
                else repository.get("reviewed_target_sha")
            )
            if (
                not isinstance(identity, Mapping)
                or identity.get("principal_id") != principal
                or identity.get("delegation_root_id") != agent.get("delegation_root_id")
                or identity.get("device_id") != host.get("device_id")
                or identity.get("session_id") != agent.get(session_field)
                or identity.get("runtime") != agent.get("runtime")
                or identity.get("model") != agent.get("model")
                or role not in agent.get("roles", [])
                or authoritative.get("submission_id") != submission_id
                or authoritative.get("review_round") != 2
                or authoritative.get("role") != role
                or authoritative.get("purpose") != service_purpose
                or authoritative.get("head_sha") != repository.get("candidate_head_sha")
                or authoritative.get("target_sha") != expected_target
            ):
                blockers.append(f"assignment_authority_mismatch:{assignment_id}")
        obligation = obligation_by_delivery.get(delivery_id)
        intent = obligation.get("intent") if isinstance(obligation, Mapping) else None
        if purpose in stage_by_purpose:
            blockers.append(f"duplicate_lifecycle_purpose:{purpose}")
        stage_by_purpose[purpose] = (item, intent if isinstance(intent, Mapping) else None)
        expected_operation = item.get("operation")
        if (
            not isinstance(intent, Mapping)
            or intent.get("assignment_id") != assignment_id
            or intent.get("project_id") != bundle.get("project_id")
            or intent.get("submission_id") != submission_id
            or intent.get("agent_principal_id") != principal
            or intent.get("runtime") != agent.get("runtime")
            or intent.get("role") != role
            or intent.get("purpose") != service_purpose
            or intent.get("operation") != expected_operation
            or intent.get("goal_digest") != expected_goal_digest
        ):
            blockers.append(f"assignment_delivery_obligation_mismatch:{assignment_id}")
        if (
            isinstance(authoritative, Mapping)
            and intent is not None
            and intent.get("input_bundle_sha256") != authoritative.get("input_bundle_hash")
        ):
            blockers.append(f"assignment_input_bundle_mismatch:{assignment_id}")
        if item.get("acceptance_kind") == "session_rebound":
            rebound_acceptance_hosts.add(host_id)
            rebound_acceptance_agents.add((host_id, principal))
            if item.get("session_stage") != "recovery":
                blockers.append(f"rebound_assignment_not_in_recovery:{assignment_id}")
            if rebound_delivery_by_host.get(host_id) != delivery_id:
                blockers.append(f"host_rebound_delivery_mismatch:{host_id}")
        requested = (
            _referenced_event(
                item.get("delivery_requested_event"),
                "delivery.requested",
                events,
                blockers,
                "delivery_requested",
            )
            if item.get("delivery_requested_event") is not None
            else None
        )
        observed = _referenced_event(
            item.get("delivery_observed_event"),
            "delivery.receiver_observed",
            events,
            blockers,
            "delivery_observed",
        )
        reobserved = (
            _referenced_event(
                item.get("delivery_reobserved_event"),
                "delivery.receiver_observed",
                events,
                blockers,
                "delivery_reobserved",
            )
            if item.get("delivery_reobserved_event") is not None
            else None
        )
        accepted = None
        if item.get("operation") == "evaluate":
            accepted_type = (
                "assignment.session_rebound"
                if item.get("acceptance_kind") == "session_rebound"
                else "assignment.accepted"
            )
            accepted = _referenced_event(
                item.get("assignment_accepted_event"),
                accepted_type,
                events,
                blockers,
                "assignment_accepted",
            )
        elif item.get("assignment_accepted_event") is not None:
            blockers.append(f"record_merge_stage_has_acceptance_event:{assignment_id}")
        expected_result = _RESULT_EVENT_BY_PURPOSE.get(purpose)
        result = _referenced_event(
            item.get("result_event"),
            expected_result or "invalid",
            events,
            blockers,
            "assignment_result",
        )
        acknowledged = _referenced_event(
            item.get("delivery_acknowledged_event"),
            "delivery.acknowledge",
            events,
            blockers,
            "delivery_acknowledged",
        )
        for label, event in (
            ("delivery_requested", requested),
            ("delivery_observed", observed),
            ("delivery_reobserved", reobserved),
            ("delivery_acknowledged", acknowledged),
        ):
            _details_match(event, {"delivery_id": delivery_id}, blockers, label)
        _details_match(
            accepted,
            {"assignment_id": assignment_id, "submission_id": submission_id},
            blockers,
            "assignment_accepted",
        )
        if purpose not in {"stale_target_move", "integration"}:
            _details_match(result, {"assignment_id": assignment_id}, blockers, "assignment_result")
        _details_match(result, {"submission_id": submission_id}, blockers, "assignment_result")
        if result is not None and result.get("event_type") == "review.recorded":
            _details_match(
                result,
                {
                    "role": role,
                    "head_sha": repository.get("candidate_head_sha"),
                    "verdict": "approve",
                },
                blockers,
                "assignment_result",
            )
        if item.get("acceptance_kind") == "session_rebound":
            for label, event in (
                ("delivery_requested", requested),
                ("delivery_observed", observed),
            ):
                if event is not None:
                    _event_actor_matches(event, host, agent, "initial_session_id", blockers, label)
            if reobserved is None:
                blockers.append(f"rebound_delivery_not_reobserved:{delivery_id}")
            else:
                _event_actor_matches(
                    reobserved,
                    host,
                    agent,
                    "recovery_session_id",
                    blockers,
                    "delivery_reobserved",
                )
            for label, event in (
                ("assignment_accepted", accepted),
                ("assignment_result", result),
                ("delivery_acknowledged", acknowledged),
            ):
                _event_actor_matches(event, host, agent, "recovery_session_id", blockers, label)
        else:
            if reobserved is not None:
                blockers.append(f"direct_delivery_has_reobservation:{delivery_id}")
            for label, event in (
                ("delivery_requested", requested),
                ("delivery_observed", observed),
                ("assignment_accepted", accepted),
                ("assignment_result", result),
                ("delivery_acknowledged", acknowledged),
            ):
                _event_actor_matches(event, host, agent, session_field, blockers, label)
        session_observations = (
            (
                ("initial", "initial_session_id", observed),
                ("recovery", "recovery_session_id", reobserved),
            )
            if item.get("acceptance_kind") == "session_rebound"
            else ((str(item.get("session_stage")), session_field, observed),)
        )
        for (
            observation_stage,
            observation_session_field,
            session_observation,
        ) in session_observations:
            session_id = agent.get(observation_session_field)
            matching_starts = [
                event
                for event in events.values()
                if event.get("event_type") == "session.started"
                and event.get("audit_source") == "coordination"
                and event.get("project_id") == bundle.get("project_id")
                and event.get("human_principal_id") == host.get("human_principal_id")
                and event.get("agent_principal_id") == principal
                and event.get("session_id") == session_id
            ]
            if len(matching_starts) != 1:
                blockers.append(
                    f"assignment_session_start_count:{assignment_id}:{observation_stage}:"
                    f"{len(matching_starts)}"
                )
                continue
            if session_observation is not None:
                try:
                    if _timestamp(matching_starts[0].get("at"), "session.started.at") >= _timestamp(
                        session_observation.get("at"), "delivery.observation.at"
                    ):
                        blockers.append(
                            f"assignment_observation_precedes_session_start:{assignment_id}"
                        )
                except AcceptanceError:
                    blockers.append(f"invalid_assignment_observation_timestamp:{assignment_id}")
        referenced = [observed, result, acknowledged]
        if requested is not None:
            referenced.insert(0, requested)
        if reobserved is not None:
            referenced.insert(1 if requested is None else 2, reobserved)
        if accepted is not None:
            referenced.insert(len(referenced) - 2, accepted)
        if all(event is not None for event in referenced):
            times = [
                _timestamp(event["at"], "event.at") for event in referenced if event is not None
            ]
            if times != sorted(times):
                blockers.append(f"assignment_lifecycle_out_of_order:{assignment_id}")
            else:
                stage_bounds[purpose] = (times[0], times[-1])
        if (
            isinstance(obligation, Mapping)
            and observed is not None
            and result is not None
            and acknowledged is not None
        ):
            try:
                obligation_created = _timestamp(
                    obligation.get("created_at"), "obligation.created_at"
                )
                obligation_resolved = _timestamp(
                    obligation.get("resolved_at"), "obligation.resolved_at"
                )
                observed_at = _timestamp(observed.get("at"), "delivery.observed.at")
                result_at = _timestamp(result.get("at"), "assignment.result.at")
                acknowledged_at = _timestamp(acknowledged.get("at"), "delivery.acknowledged.at")
                if not (
                    started is not None
                    and completed is not None
                    and started <= obligation_created <= observed_at
                    and result_at <= obligation_resolved <= acknowledged_at <= completed
                ):
                    blockers.append(f"assignment_obligation_time_mismatch:{delivery_id}")
            except AcceptanceError:
                blockers.append(f"invalid_service_obligation_timestamp:{assignment_id}")
        if item.get("acceptance_kind") == "session_rebound" and observed is not None:
            try:
                interruption_at = _timestamp(
                    agent.get("interruption", {}).get("at"), "interruption.at"
                )
                requested_at = (
                    _timestamp(requested.get("at"), "delivery.requested.at")
                    if requested is not None
                    else None
                )
                observed_at = _timestamp(observed.get("at"), "delivery.observed.at")
                reobserved_at = (
                    _timestamp(reobserved.get("at"), "delivery.reobserved.at")
                    if reobserved is not None
                    else None
                )
                if (
                    (requested_at is not None and requested_at > observed_at)
                    or observed_at >= interruption_at
                    or reobserved_at is None
                    or reobserved_at <= interruption_at
                ):
                    blockers.append(f"rebound_delivery_interruption_order:{delivery_id}")
                recovery_boundary = recovery_boundary_by_host.get(host_id)
                if (
                    recovery_boundary is None
                    or reobserved_at is None
                    or reobserved_at < max(recovery_boundary)
                ):
                    blockers.append(f"rebound_delivery_before_recovery:{delivery_id}")
            except AcceptanceError:
                blockers.append(f"invalid_rebound_timestamp:{delivery_id}")
        if result is not None and result.get("event_type") == "review.recorded":
            review_results.append(result)
        if result is not None:
            result_event_ids_by_purpose.setdefault(purpose, set()).add(str(result.get("audit_id")))
        purposes.add(purpose)
        assignment_hosts.add(host_id)
    if assignment_hosts != set(host_by_id):
        blockers.append("each_host_requires_completed_assignment")
    if rebound_acceptance_hosts != set(host_by_id):
        blockers.append("each_host_requires_rebound_assignment")
    if mode == "physical" and any(
        (host_id, principal) not in rebound_acceptance_agents
        for host_id, principal in provenance_actor_by_host.items()
    ):
        blockers.append("host_provenance_actor_did_not_complete_rebound_work")

    status_reviews = status.get("reviews", [])
    for review_event in review_results:
        details = review_event.get("details")
        match = next(
            (
                review
                for review in status_reviews
                if isinstance(review, Mapping)
                and isinstance(details, Mapping)
                and review.get("attestation_id") == details.get("attestation_id")
            ),
            None,
        )
        if not isinstance(match, Mapping) or any(
            match.get(field) != value
            for field, value in {
                "reviewer_principal_id": review_event.get("agent_principal_id"),
                "reviewed_sha": repository.get("candidate_head_sha"),
                "role": details.get("role") if isinstance(details, Mapping) else None,
                "verdict": details.get("verdict") if isinstance(details, Mapping) else None,
            }.items()
        ):
            blockers.append(f"review_status_mismatch:{review_event.get('audit_id')}")
    if (
        not {
            "old_review",
            "stale_authorization",
            "stale_target_move",
            "current_review",
            "fresh_authorization",
            "integration",
            "monitor",
        }
        <= purposes
    ):
        blockers.append("review_integration_monitor_chain_required")

    ordered_stages = (
        "old_review",
        "stale_authorization",
        "stale_target_move",
        "current_review",
        "fresh_authorization",
        "integration",
        "monitor",
    )
    old_review_bound = stage_bounds.get("old_review")
    if submission_event is not None and old_review_bound is not None:
        try:
            if _timestamp(submission_event.get("at"), "submission.at") >= old_review_bound[0]:
                blockers.append("submission_not_before_old_review")
        except AcceptanceError:
            blockers.append("invalid_submission_timestamp")
    for earlier_purpose, later_purpose in zip(ordered_stages, ordered_stages[1:]):
        earlier_bound = stage_bounds.get(earlier_purpose)
        later_bound = stage_bounds.get(later_purpose)
        if (
            earlier_bound is not None
            and later_bound is not None
            and earlier_bound[1] >= later_bound[0]
        ):
            blockers.append(f"lifecycle_stage_order:{earlier_purpose}_before_{later_purpose}")

    stale = lifecycle.get("stale_review")
    if not isinstance(stale, Mapping):
        blockers.append("stale_review_evidence_missing")
        stale = {}
    stale_authorization = _referenced_event(
        stale.get("stale_authority_event"),
        "merge.authorized",
        events,
        blockers,
        "stale_authorization",
    )
    moved = _referenced_event(
        stale.get("target_moved_event"), "merge.target_moved", events, blockers, "target_moved"
    )
    replacement = _referenced_event(
        stale.get("replacement_review_event"),
        "review.recorded",
        events,
        blockers,
        "replacement_review",
    )
    stale_authorization_id = stale.get("stale_authorization_id")
    stale_authority_stage = stage_by_purpose.get("stale_authorization")
    stale_move_stage = stage_by_purpose.get("stale_target_move")
    if (
        stale_authority_stage is None
        or stale_move_stage is None
        or stale_authority_stage[0].get("assignment_id") != stale_move_stage[0].get("assignment_id")
        or stale_authority_stage[1] is None
        or stale_authority_stage[1].get("authorization_id") is not None
        or stale_move_stage[1] is None
        or stale_move_stage[1].get("authorization_id") != stale_authorization_id
    ):
        blockers.append("stale_authority_stage_binding_mismatch")
    _details_match(
        stale_authorization,
        {
            "submission_id": submission_id,
            "authorization_id": stale_authorization_id,
            "head_sha": repository.get("candidate_head_sha"),
            "target_sha": repository.get("initial_target_sha"),
        },
        blockers,
        "stale_authorization",
    )
    _details_match(
        moved,
        {
            "submission_id": submission_id,
            "old_target_sha": repository.get("initial_target_sha"),
            "new_target_sha": repository.get("reviewed_target_sha"),
            "authorization_id": stale_authorization_id,
        },
        blockers,
        "target_moved",
    )
    if moved is not None:
        invalidated = moved.get("details", {}).get("invalidated_authorization_ids", [])
        if stale_authorization_id not in invalidated:
            blockers.append("stale_authorization_not_invalidated")
    _details_match(
        replacement,
        {"submission_id": submission_id, "head_sha": repository.get("candidate_head_sha")},
        blockers,
        "replacement_review",
    )
    if replacement is not None and replacement.get(
        "audit_id"
    ) not in result_event_ids_by_purpose.get("current_review", set()):
        blockers.append("replacement_review_not_completed_assignment")
    if stale_authorization is not None and stale_authorization.get(
        "audit_id"
    ) not in result_event_ids_by_purpose.get("stale_authorization", set()):
        blockers.append("stale_authorization_not_completed_assignment")
    if moved is not None and moved.get("audit_id") not in result_event_ids_by_purpose.get(
        "stale_target_move", set()
    ):
        blockers.append("target_move_not_completed_assignment_stage")
    if stale_authorization is not None and moved is not None and replacement is not None:
        authorization_at = _timestamp(stale_authorization["at"], "authorization.at")
        moved_at = _timestamp(moved["at"], "moved.at")
        replacement_at = _timestamp(replacement["at"], "replacement.at")
        earlier_review = any(
            _timestamp(event["at"], "review.at") < authorization_at for event in review_results
        )
        if not earlier_review or not authorization_at < moved_at < replacement_at:
            blockers.append("stale_review_was_not_replaced_after_target_move")
    if moved is not None and revision_event is not None:
        current_review_bound = stage_bounds.get("current_review")
        if current_review_bound is None or not (
            _timestamp(moved["at"], "moved.at")
            < _timestamp(revision_event["at"], "revision.at")
            < current_review_bound[0]
        ):
            blockers.append("revision_not_between_target_move_and_current_review")

    effect = lifecycle.get("effect")
    if not isinstance(effect, Mapping):
        blockers.append("effect_evidence_missing")
        effect = {}
    merge_event = _referenced_event(
        effect.get("merge_event"), "merge.recorded", events, blockers, "merge"
    )
    monitor_event = _referenced_event(
        effect.get("monitor_event"), "monitor.healthy", events, blockers, "monitor"
    )
    fresh_authorization = _referenced_event(
        effect.get("fresh_authority_event"),
        "merge.authorized",
        events,
        blockers,
        "fresh_authority",
    )
    merge_id = effect.get("merge_id")
    if fresh_authorization is not None and fresh_authorization.get(
        "audit_id"
    ) not in result_event_ids_by_purpose.get("fresh_authorization", set()):
        blockers.append("fresh_authority_not_completed_assignment")
    if effect.get("merge_event") not in result_event_ids_by_purpose.get("integration", set()):
        blockers.append("merge_effect_not_completed_integration_assignment")
    if effect.get("monitor_event") not in result_event_ids_by_purpose.get("monitor", set()):
        blockers.append("monitor_effect_not_completed_monitor_assignment")
    _details_match(
        merge_event,
        {
            "submission_id": submission_id,
            "merge_id": merge_id,
            "merge_commit_sha": repository.get("current_target_sha"),
        },
        blockers,
        "merge",
    )
    _details_match(
        monitor_event,
        {"submission_id": submission_id, "merge_id": merge_id},
        blockers,
        "monitor",
    )
    if merge_event is not None:
        authorization_id = merge_event.get("details", {}).get("authorization_id")
        if not isinstance(authorization_id, str) or authorization_id == stale_authorization_id:
            blockers.append("merge_did_not_use_fresh_authorization")
        _details_match(
            fresh_authorization,
            {
                "submission_id": submission_id,
                "authorization_id": authorization_id,
                "head_sha": repository.get("candidate_head_sha"),
                "target_sha": repository.get("reviewed_target_sha"),
                "prospective_merge_sha": repository.get("current_target_sha"),
            },
            blockers,
            "fresh_authority",
        )
        if fresh_authorization is not None:
            integration_assignment_ids = {
                str(item.get("assignment_id"))
                for item in lifecycle.get("assignments", [])
                if isinstance(item, Mapping) and item.get("purpose") == "integration"
            }
            if (
                fresh_authorization.get("details", {}).get("assignment_id")
                not in integration_assignment_ids
            ):
                blockers.append("fresh_authority_not_integration_assignment")
        fresh_stage = stage_by_purpose.get("fresh_authorization")
        integration_stage = stage_by_purpose.get("integration")
        if (
            fresh_stage is None
            or integration_stage is None
            or fresh_stage[0].get("assignment_id") != integration_stage[0].get("assignment_id")
            or fresh_stage[1] is None
            or fresh_stage[1].get("authorization_id") is not None
            or integration_stage[1] is None
            or integration_stage[1].get("authorization_id") != authorization_id
        ):
            blockers.append("fresh_authority_stage_binding_mismatch")
    if status.get("merge_id") != merge_id:
        blockers.append("final_status_merge_mismatch")
    merge_events = [
        event
        for event in events.values()
        if event.get("event_type") == "merge.recorded"
        and isinstance(event.get("details"), Mapping)
        and event["details"].get("submission_id") == submission_id
    ]
    if len(merge_events) != 1:
        blockers.append("exactly_one_merge_effect_required")
    if merge_event is not None and monitor_event is not None and fresh_authorization is not None:
        if not (
            _timestamp(fresh_authorization["at"], "fresh_authority.at")
            < _timestamp(merge_event["at"], "merge.at")
            < _timestamp(monitor_event["at"], "monitor.at")
        ):
            blockers.append("monitor_not_after_merge")
    if effect.get("next_action") != "none_terminal_closed":
        blockers.append("terminal_next_action_not_recorded")
    return sorted(set(blockers))


def verify_bundle(bundle: Mapping[str, Any]) -> AcceptanceReport:
    """Verify schema, cross-source identity bindings and lifecycle ordering."""

    try:
        _reject_secrets(bundle)
    except AcceptanceError as exc:
        return AcceptanceReport(
            schema_valid=False,
            evidence_consistent=False,
            physical_acceptance=False,
            verdict="invalid",
            blockers=(str(exc),),
            bundle_sha256=None,
            evidence_mode=(
                str(bundle.get("evidence_mode")) if isinstance(bundle, Mapping) else None
            ),
        )
    schema_blockers = _schema_blockers(bundle)
    if schema_blockers:
        return AcceptanceReport(
            schema_valid=False,
            evidence_consistent=False,
            physical_acceptance=False,
            verdict="invalid",
            blockers=tuple(schema_blockers),
            bundle_sha256=(
                str(bundle.get("bundle_sha256")) if isinstance(bundle, Mapping) else None
            ),
            evidence_mode=(
                str(bundle.get("evidence_mode")) if isinstance(bundle, Mapping) else None
            ),
        )
    blockers = _verify_consistency(bundle)
    consistent = not blockers
    mode = str(bundle.get("evidence_mode"))
    physical = False
    verdict = (
        "physical_evidence_consistent"
        if consistent and mode == "physical"
        else "simulation_consistent"
        if consistent
        else "blocked"
    )
    report_blockers = (
        (*blockers, "physical_provenance_review_required")
        if consistent and mode == "physical"
        else tuple(blockers)
    )
    return AcceptanceReport(
        schema_valid=True,
        evidence_consistent=consistent,
        physical_acceptance=physical,
        verdict=verdict,
        blockers=tuple(report_blockers),
        bundle_sha256=str(bundle.get("bundle_sha256")),
        evidence_mode=mode,
    )


def verify_online_bundle(
    bundle: Mapping[str, Any],
    service_config: Mapping[str, Any],
    *,
    backend_factory: Any = RemoteCoordinationBackend,
    environ: Mapping[str, str] | None = None,
) -> AcceptanceReport:
    """Grant physical acceptance only after a fresh authenticated service read."""

    offline = verify_bundle(bundle)
    if not offline.evidence_consistent:
        return offline

    def blocked(*reasons: str) -> AcceptanceReport:
        return AcceptanceReport(
            schema_valid=offline.schema_valid,
            evidence_consistent=False,
            physical_acceptance=False,
            verdict="blocked",
            blockers=tuple(sorted(set(reasons))),
            bundle_sha256=offline.bundle_sha256,
            evidence_mode=offline.evidence_mode,
        )

    if bundle.get("evidence_mode") != "physical":
        return blocked("online_physical_evidence_required")
    lifecycle = bundle.get("lifecycle")
    if not isinstance(lifecycle, Mapping):  # pragma: no cover - schema checked above
        return blocked("bundle_structure_unavailable")
    if service_config.get("project_id") != bundle.get("project_id") or service_config.get(
        "submission_id"
    ) != lifecycle.get("submission_id"):
        return blocked("online_service_config_binding_mismatch")

    live_audit, live_status = capture_service(
        service_config,
        backend_factory=backend_factory,
        environ=environ,
    )
    service = bundle.get("service")
    if not isinstance(service, Mapping):  # pragma: no cover - schema checked above
        return blocked("bundle_structure_unavailable")
    if service.get("events") != live_audit.get("events"):
        return blocked("live_service_history_mismatch")
    if service.get("snapshot_sha256") != live_audit.get("snapshot_sha256"):
        return blocked("live_service_snapshot_mismatch")

    def stable_status(value: Mapping[str, Any]) -> dict[str, Any]:
        result = deepcopy(dict(value))
        for field in ("protocol_version", "request_id", "server_time"):
            result.pop(field, None)
        return result

    embedded_status = service.get("approval_status")
    if not isinstance(embedded_status, Mapping) or stable_status(embedded_status) != stable_status(
        live_status
    ):
        return blocked("live_approval_status_mismatch")

    live_bundle = deepcopy(dict(bundle))
    live_bundle["service"]["events"] = deepcopy(live_audit["events"])
    live_bundle["service"]["approval_status"] = deepcopy(live_status)
    live_bundle["service"]["snapshot_sha256"] = live_audit["snapshot_sha256"]
    live_bundle["service"]["audit_export_sha256"] = _digest(live_audit)
    live_bundle["service"]["status_export_sha256"] = _digest(live_status)
    live_report = verify_bundle(seal_bundle(live_bundle))
    if not live_report.evidence_consistent:
        return blocked(*live_report.blockers)
    return AcceptanceReport(
        schema_valid=True,
        evidence_consistent=True,
        physical_acceptance=True,
        verdict="physical_acceptance_verified",
        blockers=(),
        bundle_sha256=offline.bundle_sha256,
        evidence_mode="physical",
    )


def write_new_json(path: Path, value: Mapping[str, Any]) -> None:
    """Publish one owner-only JSON artifact without overwriting prior evidence."""

    _reject_secrets(value)
    destination = Path(path)
    if destination.exists() or destination.is_symlink():
        raise AcceptanceError(f"output already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(destination, flags, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", closefd=True) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise AcceptanceError(f"could not publish output {destination}: {exc}") from exc


def main(arguments: Sequence[str] | None = None) -> int:
    """CLI for local capture, bundle assembly and deterministic verification."""

    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    capture_parser = sub.add_parser("capture-host")
    capture_parser.add_argument("config", type=Path)
    capture_parser.add_argument("output", type=Path)
    session_parser = sub.add_parser("capture-session")
    session_parser.add_argument("config", type=Path)
    session_parser.add_argument("output", type=Path)
    service_parser = sub.add_parser("capture-service")
    service_parser.add_argument("config", type=Path)
    service_parser.add_argument("audit_output", type=Path)
    service_parser.add_argument("status_output", type=Path)
    provenance_parser = sub.add_parser("record-provenance")
    provenance_parser.add_argument("config", type=Path)
    provenance_parser.add_argument("output", type=Path)
    assemble_parser = sub.add_parser("assemble")
    assemble_parser.add_argument("manifest", type=Path)
    assemble_parser.add_argument("output", type=Path)
    verify_parser = sub.add_parser("verify")
    verify_parser.add_argument("bundle", type=Path)
    verify_parser.add_argument(
        "--schema-only",
        action="store_true",
        help="return success for a consistent simulation while retaining a non-physical verdict",
    )
    online_parser = sub.add_parser("verify-online")
    online_parser.add_argument("bundle", type=Path)
    online_parser.add_argument("service_config", type=Path)
    args = parser.parse_args(list(arguments) if arguments is not None else None)
    try:
        if args.command == "capture-host":
            config = load_json(args.config)
            write_new_json(args.output, capture_host(config))
            print(json.dumps({"ok": True, "output": str(args.output)}, sort_keys=True))
            return 0
        if args.command == "capture-session":
            config = load_json(args.config)
            write_new_json(args.output, capture_session(config))
            print(json.dumps({"ok": True, "output": str(args.output)}, sort_keys=True))
            return 0
        if args.command == "capture-service":
            if (
                args.audit_output.exists()
                or args.audit_output.is_symlink()
                or args.status_output.exists()
                or args.status_output.is_symlink()
            ):
                raise AcceptanceError("service capture outputs must not already exist")
            config = load_json(args.config)
            audit, status = capture_service(config)
            write_new_json(args.audit_output, audit)
            write_new_json(args.status_output, status)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "audit_output": str(args.audit_output),
                        "status_output": str(args.status_output),
                    },
                    sort_keys=True,
                )
            )
            return 0
        if args.command == "record-provenance":
            config = load_json(args.config)
            write_new_json(args.output, record_host_provenance(config))
            print(json.dumps({"ok": True, "output": str(args.output)}, sort_keys=True))
            return 0
        if args.command == "assemble":
            manifest = load_json(args.manifest)
            bundle = assemble_bundle(manifest, base_directory=args.manifest.parent)
            report = verify_bundle(bundle)
            if not report.evidence_consistent:
                print(json.dumps(report.as_dict(), sort_keys=True))
                return 1
            write_new_json(args.output, bundle)
            print(json.dumps(report.as_dict(), sort_keys=True))
            return 0 if report.physical_acceptance else 1
        if args.command == "verify-online":
            bundle = load_json(args.bundle)
            config = load_json(args.service_config)
            report = verify_online_bundle(bundle, config)
            print(json.dumps(report.as_dict(), sort_keys=True))
            return 0 if report.physical_acceptance else 1
        bundle = load_json(args.bundle)
        report = verify_bundle(bundle)
        print(json.dumps(report.as_dict(), sort_keys=True))
        return (
            0
            if report.physical_acceptance or (args.schema_only and report.evidence_consistent)
            else 1
        )
    except AcceptanceError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


__all__ = [
    "AcceptanceError",
    "AcceptanceReport",
    "assemble_bundle",
    "capture_host",
    "capture_service",
    "capture_session",
    "load_json",
    "main",
    "seal_bundle",
    "record_host_provenance",
    "verify_bundle",
    "verify_online_bundle",
    "write_new_json",
]


if __name__ == "__main__":
    raise SystemExit(main())
