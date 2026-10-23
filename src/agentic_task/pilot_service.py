"""Fail-closed entrypoint for the repository-scoped governance pilot.

The entrypoint deliberately owns no implicit defaults that can grant authority.
Its one-shot migration mode owns schema changes and the checked-in disabled
identity binding. Its long-running service mode uses a separate restricted
database role, derives activation evidence from PostgreSQL plus a protected-
policy bundle, and constructs the project-bound ASGI application explicitly.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
import uuid

from agentic_task.deployment_profile import (DeploymentProfile, DeploymentProfileError,
    PILOT_BOOTSTRAP, pilot_context, require_pilot, remote_identity, lock_repository_registration)
from agentic_task.approval import (
    AgentIdentity,
    ApprovalEngine,
    ConstitutionalIdentity,
    Role,
    WorkerRegistration,
)
from agentic_task.auth import CredentialClaims, CredentialError, CredentialIssuer, CredentialVerifier
from agentic_task.credential_authority import PostgresCredentialAuthority
from agentic_task.claim_authority import (
    ClaimAuthorityError,
    claim_authority_digest,
)
from agentic_task.coordination import InMemoryCoordinationBackend
from agentic_task.governance_policy import normalize_remote, validate_policy
from agentic_task.postgres import PostgresStore
from agentic_task.protected_paths import is_protected_control_path
from agentic_task.remote import OPERATION_PATHS
from agentic_task.reviewer_policy import (
    REVIEWER_SYSTEM_POLICY_SHA256,
    REVIEWER_SYSTEM_POLICY_VERSION,
)
from agentic_task.service import POLICY_BINDING_FIELDS, create_app
from agentic_task.vendor_identity import require_canonical_vendor


if TYPE_CHECKING:
    from agentic_task.personal_ruleset_policy import PersonalStructuralProof


EXPECTED_PROJECT_ID = PILOT_BOOTSTRAP.project_id
EXPECTED_ORGANIZATION_ID = PILOT_BOOTSTRAP.organization_id
BOOTSTRAP_CANONICAL_REMOTE = PILOT_BOOTSTRAP.canonical_remote
EXPECTED_GIT_HOST_REPOSITORY_ID = PILOT_BOOTSTRAP.git_host_repository_id
EXPECTED_SERVICE_IDENTITY = PILOT_BOOTSTRAP.service_identity
EXPECTED_TARGET_BRANCH = PILOT_BOOTSTRAP.target_branch
EXPECTED_GITHUB_OWNER = PILOT_BOOTSTRAP.github_owner
EXPECTED_GITHUB_REPOSITORY = PILOT_BOOTSTRAP.github_repository
GOVERNANCE_CHECK = PILOT_BOOTSTRAP.governance_check
ISOLATED_VERIFICATION_CHECK = PILOT_BOOTSTRAP.isolated_verification_check
REQUIRED_GITHUB_CHECKS = tuple(PILOT_BOOTSTRAP.required_check_apps)
REQUIRED_GITHUB_CHECK_APPS = dict(PILOT_BOOTSTRAP.required_check_apps)
REQUIRED_PROTECTION_ASSERTIONS = frozenset(
    {
        "strict_app_bound_status_checks",
        "pull_request_review_gate_absent",
        "integration_app_only",
        "admins_enforced",
        "force_pushes_blocked",
        "deletions_blocked",
    }
)
MAX_POLICY_EVIDENCE_TTL_SECONDS = 300
INACTIVE_POLICY_COMMIT = "0" * 40
INACTIVE_POLICY_HASH = "0" * 64
INACTIVE_POLICY_VERSION = "inactive"
_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_HASH_RE = re.compile(r"[0-9a-f]{64}\Z")
_DB_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}\Z")
_GITHUB_OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")


class ConfigurationError(RuntimeError):
    """Safe startup failure whose message never includes a secret value."""


def consume_personal_fixture_bundle(
    envelope_json: bytes | str,
    key: bytes,
    *,
    context: DeploymentProfile,
    expected_integration_app_id: int,
    expected_policy_commit: str,
    expected_policy_blob_sha: str,
    expected_policy_hash: str,
    policy_json: bytes | str,
    now: Callable[[], int],
) -> PersonalStructuralProof:
    """Validate a synthetic fixture without producing active policy evidence."""
    from agentic_task.personal_ruleset_policy import consume_personal_fixture

    return consume_personal_fixture(
        envelope_json,
        key,
        context=context,
        expected_integration_app_id=expected_integration_app_id,
        expected_policy_commit=expected_policy_commit,
        expected_policy_blob_sha=expected_policy_blob_sha,
        expected_policy_hash=expected_policy_hash,
        policy_json=policy_json,
        now=now,
    )


@dataclass(frozen=True)
class PilotCatalog:
    raw_hash: str
    clones: tuple[Mapping[str, str], ...]
    coordination_identities: tuple[Mapping[str, Any], ...]
    human_principals: Mapping[str, str]
    principals: Mapping[str, ConstitutionalIdentity]
    workers: tuple[WorkerRegistration, ...]
    allowed_model_families: frozenset[str]
    principal_records: tuple[Mapping[str, Any], ...] = ()


def _canonical_hash(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def pilot_remote_identity(remote: object) -> tuple[str, str, str]:
    try:
        context = pilot_context(remote)
        return context.canonical_remote, context.github_owner, context.github_repository
    except DeploymentProfileError as exc:
        raise ConfigurationError(str(exc)) from exc


def _context(remote: object, context: DeploymentProfile | None = None, *, active: bool = False) -> DeploymentProfile:
    try:
        selected = pilot_context(remote) if context is None else context
        if type(selected) is not DeploymentProfile or selected.canonical_remote != remote:
            raise DeploymentProfileError("canonical remote conflicts with selected deployment context")
        if active:
            require_pilot(selected)
        return selected
    except DeploymentProfileError as exc:
        raise ConfigurationError(str(exc)) from exc


def _valid_policy_evidence_signature(bundle: Mapping[str, Any], key: bytes) -> bool:
    signature = bundle.get("signature")
    if not isinstance(signature, str) or not signature.startswith("hmac-sha256:"):
        return False
    payload = {name: value for name, value in bundle.items() if name != "signature"}
    expected = hmac.new(
        key,
        b"multi-agentic-policy-evidence-v1\0" + _canonical_bytes(payload),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(signature.removeprefix("hmac-sha256:"), expected)


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"{label} is unavailable or invalid JSON") from exc
    if not isinstance(value, dict):
        raise ConfigurationError(f"{label} must be a JSON object")
    return value


def _required_path(environment: Mapping[str, str], name: str) -> Path:
    raw = environment.get(name, "")
    if not raw or raw != raw.strip():
        raise ConfigurationError(f"{name} must name a readable file")
    return Path(raw)


def _read_secret(environment: Mapping[str, str], name: str, *, minimum_bytes: int) -> bytes:
    path = _required_path(environment, name)
    try:
        value = path.read_bytes().rstrip(b"\r\n")
    except OSError as exc:
        raise ConfigurationError(f"{name} does not name a readable secret file") from exc
    if len(value) < minimum_bytes or b"\x00" in value:
        raise ConfigurationError(f"{name} contains invalid secret material")
    return value


def database_dsn(environment: Mapping[str, str]) -> str:
    password = _read_secret(environment, "AGENTIC_DB_PASSWORD_FILE", minimum_bytes=16)
    try:
        decoded_password = password.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigurationError("AGENTIC_DB_PASSWORD_FILE must contain UTF-8 text") from exc

    host = environment.get("AGENTIC_DB_HOST", "127.0.0.1")
    user = environment.get("AGENTIC_DB_USER", "agentic_runtime")
    name = environment.get("AGENTIC_DB_NAME", "agentic_governance")
    sslmode = environment.get("AGENTIC_DB_SSLMODE", "require")
    try:
        port = int(environment.get("AGENTIC_DB_PORT", "5432"))
    except ValueError as exc:
        raise ConfigurationError("AGENTIC_DB_PORT must be an integer") from exc
    if not host or any(character in host for character in "/?#@"):
        raise ConfigurationError("AGENTIC_DB_HOST is invalid")
    if not _DB_IDENTIFIER_RE.fullmatch(user) or not _DB_IDENTIFIER_RE.fullmatch(name):
        raise ConfigurationError("database user and name must be normalized identifiers")
    if not 1 <= port <= 65535:
        raise ConfigurationError("AGENTIC_DB_PORT is outside the valid range")
    if sslmode not in {"disable", "prefer", "require", "verify-ca", "verify-full"}:
        raise ConfigurationError("AGENTIC_DB_SSLMODE is invalid")
    encoded_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    dsn = (
        f"postgresql://{quote(user, safe='')}:{quote(decoded_password, safe='')}"
        f"@{encoded_host}:{port}/{quote(name, safe='')}?sslmode={sslmode}"
    )
    if environment.get("AGENTIC_PROCESS_MODE") in {"dispatch-comments", "dispatch-merges"}:
        dsn += "&connect_timeout=5&options=" + quote("-c statement_timeout=10000 -c lock_timeout=3000", safe="")
    return dsn


def load_registration(path: Path, *, context: DeploymentProfile = PILOT_BOOTSTRAP) -> dict[str, Any]:
    registration = _load_json_object(path, "pilot registration")
    return _validate_registration_template(registration, context)


def _validate_registration_template(registration: Mapping[str, Any], context: DeploymentProfile) -> dict[str, Any]:
    _context(registration.get("canonical_remote"), context)
    required = {
        "schema_version",
        "organization_id",
        "organization_name",
        "project_id",
        "canonical_remote",
        "git_host_repository_id",
        "service_identity",
        "target_branch",
        "enabled",
        "active_policy_commit",
        "active_policy_hash",
        "policy_version",
    }
    if set(registration) != required:
        raise ConfigurationError("pilot registration has unexpected fields")
    expected = {
        "schema_version": "1.0",
        "organization_id": context.organization_id,
        "project_id": context.project_id,
        "git_host_repository_id": context.git_host_repository_id,
        "service_identity": context.service_identity,
        "target_branch": context.target_branch,
        "enabled": False,
        "active_policy_commit": None,
        "active_policy_hash": None,
        "policy_version": None,
    }
    if registration.get("enabled") is not False or any(registration.get(key) != value for key, value in expected.items()):
        raise ConfigurationError("pilot registration is not the disabled example-consumer binding")
    if registration["canonical_remote"] != context.canonical_remote:
        raise ConfigurationError(
            "pilot registration canonical remote does not match example-consumer"
        )
    organization_name = registration.get("organization_name")
    if not isinstance(organization_name, str) or not organization_name.strip():
        raise ConfigurationError("pilot registration organization name is invalid")
    return dict(registration)


REGISTRATION_FIELDS = (
    "project_id", "organization_id", "canonical_remote", "git_host_repository_id",
    "service_identity", "target_branch", "enabled", "active_policy_commit",
    "active_policy_hash", "policy_version", "emergency_stopped_at",
)


def ensure_disabled_registration(
    store: PostgresStore, template: Mapping[str, Any], *,
    context: DeploymentProfile | None = None,
) -> dict[str, Any]:
    """Seed a disabled binding; default pilot migration preserves existing state."""
    selected_context = PILOT_BOOTSTRAP if context is None else context
    _validate_registration_template(template, selected_context)
    with store.transaction() as cursor:
        try:
            lock_repository_registration(cursor, selected_context)
        except DeploymentProfileError as exc:
            raise ConfigurationError(str(exc)) from exc
        cursor.execute("SELECT " + ",".join(REGISTRATION_FIELDS) +
                       " FROM repositories WHERE project_id=%s FOR UPDATE", (selected_context.project_id,))
        row = cursor.fetchone()
        if row is not None:
            registration = dict(zip(REGISTRATION_FIELDS, row, strict=True))
            _require_database_registration_scope(registration, context=context)
            if context is None:
                # Redeployment retains the stored pilot owner and policy state.
                # Explicit contexts still require the exact inactive binding below.
                return registration
            if registration["enabled"] is not False or any(registration[key] is not None for key in (
                    "active_policy_commit", "active_policy_hash", "policy_version", "emergency_stopped_at")):
                raise ConfigurationError("registration must be disabled with null active policy fields")
            return registration
        cursor.execute(
            "INSERT INTO organizations(id,name) VALUES (%s,%s) ON CONFLICT (id) DO NOTHING",
            (selected_context.organization_id, template["organization_name"]),
        )
        cursor.execute(
            "INSERT INTO repositories(project_id,organization_id,canonical_remote,git_host_repository_id,"
            "service_identity,target_branch,enabled) VALUES (%s,%s,%s,%s,%s,%s,false)",
            (selected_context.project_id, selected_context.organization_id, selected_context.canonical_remote,
             selected_context.git_host_repository_id, selected_context.service_identity, selected_context.target_branch),
        )
        cursor.execute("SELECT " + ",".join(REGISTRATION_FIELDS) +
                       " FROM repositories WHERE project_id=%s", (selected_context.project_id,))
        row = cursor.fetchone()
        if row is None:
            raise ConfigurationError("registration could not be provisioned")
        registration = dict(zip(REGISTRATION_FIELDS, row, strict=True))
        _require_database_registration_scope(registration, context=selected_context)
        return registration


def require_existing_registration(
    store: PostgresStore, template: Mapping[str, Any], *,
    context: DeploymentProfile | None = None,
) -> dict[str, Any]:
    """Read and verify the provisioned pilot binding without mutating PostgreSQL."""

    registration = store.registered_repository(context.project_id if context else PILOT_BOOTSTRAP.project_id)
    if registration is None:
        raise ConfigurationError("pilot registration has not been migrated")
    _require_database_registration_scope(registration, context=context)
    if registration["organization_id"] != template["organization_id"]:
        raise ConfigurationError("database registration organization conflicts with the pilot")
    return registration


def derive_policy_evidence(
    bundle_path: Path,
    registration: Mapping[str, Any],
    policy_evidence_key: bytes,
    *,
    clock: Callable[[], int] = lambda: int(datetime.now(timezone.utc).timestamp()),
    expected_integration_app_id: int | None = None,
    context: DeploymentProfile | None = None,
) -> tuple[dict[str, Any], Mapping[str, Any] | None]:
    context = _context(registration.get("canonical_remote"), context)
    _require_database_registration_scope(registration, context=context)
    expected_remote, expected_owner, expected_repository = remote_identity(context.canonical_remote)
    expected_repository_full_name = f"{expected_owner}/{expected_repository}"
    now = clock()
    if isinstance(now, bool) or not isinstance(now, int) or now < 0:
        raise ConfigurationError("policy evidence clock must return a non-negative epoch")
    bundle = _load_json_object(bundle_path, "protected policy bundle")
    required = {
        "schema_version",
        "organization_id",
        "project_id",
        "canonical_remote",
        "git_host_repository_id",
        "target_branch",
        "policy_commit",
        "policy",
        "verified_at",
        "expires_at",
        "verification",
        "signature",
    }
    if set(bundle) != required or bundle.get("schema_version") != "1.0":
        raise ConfigurationError("protected policy bundle has unexpected fields")
    static_expected = {
        "organization_id": context.organization_id,
        "project_id": context.project_id,
        "git_host_repository_id": context.git_host_repository_id,
        "target_branch": context.target_branch,
    }
    if any(str(bundle.get(key)) != value for key, value in static_expected.items()):
        raise ConfigurationError("protected policy bundle is bound to another repository")
    try:
        bundle_remote = _context(bundle.get("canonical_remote"), context).canonical_remote
    except ConfigurationError as exc:
        raise ConfigurationError("protected policy bundle canonical remote is invalid") from exc
    if bundle_remote != expected_remote:
        raise ConfigurationError("protected policy bundle canonical remote is invalid")

    policy = bundle.get("policy")
    commit = bundle.get("policy_commit")
    verification = bundle.get("verification")
    signature = bundle.get("signature")
    verified_at = bundle.get("verified_at")
    expires_at = bundle.get("expires_at")
    enabled = registration.get("enabled") is True
    emergency_stopped = registration.get("emergency_stopped_at") is not None
    if (
        policy is None
        and commit is None
        and verification is None
        and signature is None
        and verified_at is None
        and expires_at is None
    ):
        if enabled and not emergency_stopped:
            raise ConfigurationError("enabled registration lacks protected-branch policy evidence")
        return (
            {
                "organization_id": context.organization_id,
                "project_id": context.project_id,
                "canonical_remote": expected_remote,
                "git_host_repository_id": context.git_host_repository_id,
                "service_identity": context.service_identity,
                "target_branch": context.target_branch,
                "policy_version": INACTIVE_POLICY_VERSION,
                "policy_commit": INACTIVE_POLICY_COMMIT,
                "policy_hash": INACTIVE_POLICY_HASH,
                "active": False,
                "protected_branch_verified": False,
                "registration_matches": False,
                "verified_at": now,
                "expires_at": now + MAX_POLICY_EVIDENCE_TTL_SECONDS,
            },
            None,
        )
    _context(context.canonical_remote, context, active=True)
    if not _valid_policy_evidence_signature(bundle, policy_evidence_key):
        raise ConfigurationError("protected policy bundle signature is invalid")
    if not isinstance(policy, dict) or not isinstance(commit, str) or not _SHA_RE.fullmatch(commit):
        raise ConfigurationError("protected policy bundle commit or policy is invalid")
    verification_fields = {
        "source",
        "repository_full_name",
        "repository_private",
        "repository_owner_type",
        "organization_owned",
        "default_branch",
        "branch_protected",
        "branch_protection_hash",
        "protection",
        "policy_blob_sha",
        "required_check_apps",
        "integration_app_id",
        "integration_app_slug",
    }
    if not isinstance(verification, dict) or set(verification) != verification_fields:
        raise ConfigurationError("protected policy verification metadata is invalid")
    protection = verification.get("protection")
    if not all(
        (
            verification.get("source") == "authenticated-github-api",
            verification.get("repository_full_name") == expected_repository_full_name,
            verification.get("repository_private") is True,
            verification.get("repository_owner_type") == "Organization",
            verification.get("organization_owned") is True,
            verification.get("default_branch") == context.target_branch,
            verification.get("branch_protected") is True,
            isinstance(verification.get("branch_protection_hash"), str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", verification["branch_protection_hash"])),
            isinstance(verification.get("policy_blob_sha"), str)
            and bool(_SHA_RE.fullmatch(verification["policy_blob_sha"])),
            verification.get("required_check_apps") == context.required_check_apps,
            isinstance(verification.get("integration_app_id"), int)
            and not isinstance(verification.get("integration_app_id"), bool)
            and verification["integration_app_id"] > 0,
            verification.get("integration_app_slug") == context.integration_app_slug,
            isinstance(protection, dict)
            and set(protection) == REQUIRED_PROTECTION_ASSERTIONS
            and all(protection[name] is True for name in REQUIRED_PROTECTION_ASSERTIONS),
        )
    ):
        raise ConfigurationError("protected policy verification did not satisfy the baseline")
    if expected_integration_app_id is not None and (
        isinstance(expected_integration_app_id, bool)
        or expected_integration_app_id <= 0
        or verification["integration_app_id"] != expected_integration_app_id
    ):
        raise ConfigurationError("protected policy evidence names another integration GitHub App")
    if (
        isinstance(verified_at, bool)
        or not isinstance(verified_at, int)
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, int)
        or verified_at > now
        or expires_at <= now
        or expires_at <= verified_at
        or expires_at - verified_at > MAX_POLICY_EVIDENCE_TTL_SECONDS
        or now - verified_at > MAX_POLICY_EVIDENCE_TTL_SECONDS
    ):
        raise ConfigurationError("protected policy evidence is stale or expired")
    try:
        validate_policy(policy)
    except Exception as exc:
        raise ConfigurationError(
            "protected policy bundle does not satisfy the policy schema"
        ) from exc

    policy_hash = _canonical_hash(policy)
    repository = policy.get("repository")
    assert isinstance(repository, Mapping)
    policy_binding_matches = all(
        (
            policy.get("project_id") == context.project_id,
            policy.get("service_identity") == context.service_identity,
            context.target_branch in policy.get("target_branches", []),
            _context(repository.get("canonical_remote"), context).canonical_remote == expected_remote,
            str(repository.get("git_host_repository_id")) == context.git_host_repository_id,
        )
    )
    registration_matches = all(
        (
            policy_binding_matches,
            registration.get("active_policy_commit") == commit,
            registration.get("active_policy_hash") == policy_hash,
            registration.get("policy_version") == policy.get("policy_version"),
        )
    )
    protected_branch_verified = policy_binding_matches and bool(commit)
    active = (
        enabled and not emergency_stopped and protected_branch_verified and registration_matches
    )
    if enabled and not emergency_stopped and not active:
        raise ConfigurationError(
            "enabled registration does not match protected-branch policy evidence"
        )
    return (
        {
            "organization_id": context.organization_id,
            "project_id": context.project_id,
            "canonical_remote": expected_remote,
            "git_host_repository_id": context.git_host_repository_id,
            "service_identity": context.service_identity,
            "target_branch": context.target_branch,
            "policy_version": policy.get("policy_version"),
            "policy_commit": commit,
            "policy_hash": policy_hash,
            "active": active,
            "protected_branch_verified": protected_branch_verified,
            "registration_matches": registration_matches,
            "verified_at": verified_at,
            "expires_at": expires_at,
        },
        policy,
    )


def _require_database_registration_scope(registration: Mapping[str, Any], *, context: DeploymentProfile | None = None) -> None:
    context = _context(registration.get("canonical_remote"), context)
    exact = {
        "canonical_remote": context.canonical_remote,
        "organization_id": context.organization_id,
        "project_id": context.project_id,
        "git_host_repository_id": context.git_host_repository_id,
        "service_identity": context.service_identity,
        "target_branch": context.target_branch,
    }
    if any(registration.get(key) != value for key, value in exact.items()):
        raise ConfigurationError("database registration is outside the example-consumer pilot")
    if not isinstance(registration.get("enabled"), bool):
        raise ConfigurationError("database registration enabled flag is invalid")


def policy_evidence_resolver(
    store: PostgresStore,
    bundle_path: Path,
    policy_evidence_key: bytes,
    *,
    clock: Callable[[], int] = lambda: int(datetime.now(timezone.utc).timestamp()),
    expected_integration_app_id: int | None = None,
    context: DeploymentProfile | None = None,
    allow_active: bool,
) -> Callable[[], Mapping[str, Any]]:
    """Resolve current DB registration plus current signed bundle for every request."""

    initial = store.registered_repository(context.project_id if context else PILOT_BOOTSTRAP.project_id)
    if initial is None:
        raise ConfigurationError("pilot registration disappeared from PostgreSQL")
    context = _context(initial.get("canonical_remote"), context)

    def resolve() -> Mapping[str, Any]:
        registration = store.registered_repository(context.project_id)
        if registration is None:
            raise ConfigurationError("pilot registration disappeared from PostgreSQL")
        evidence, _ = derive_policy_evidence(
            bundle_path,
            registration,
            policy_evidence_key,
            clock=clock,
            expected_integration_app_id=expected_integration_app_id,
            context=context,
        )
        if evidence.get("active") is True and not allow_active:
            raise ConfigurationError(
                "pilot activation requires a restart with the Git-host authority configured"
            )
        return evidence

    return resolve


def _require_string(record: Mapping[str, Any], key: str, label: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value or value != value.strip():
        raise ConfigurationError(f"{label} {key} must be a normalized string")
    return value


def load_worker_catalog(
    path: Path,
    *,
    canonical_remote: str,
) -> PilotCatalog:
    expected_remote = pilot_remote_identity(canonical_remote)[0]
    raw = _load_json_object(path, "worker catalog")
    if set(raw) != {"schema_version", "project_id", "clones", "principals"}:
        raise ConfigurationError("worker catalog has unexpected fields")
    if raw.get("schema_version") != "1.0" or raw.get("project_id") != EXPECTED_PROJECT_ID:
        raise ConfigurationError("worker catalog is not scoped to example-consumer-pilot")
    if not isinstance(raw.get("clones"), list) or not isinstance(raw.get("principals"), list):
        raise ConfigurationError("worker catalog clones and principals must be lists")

    clones: list[Mapping[str, str]] = []
    clone_keys: set[tuple[str, str]] = set()
    for index, item in enumerate(raw["clones"]):
        label = f"worker catalog clone {index}"
        if not isinstance(item, dict) or set(item) != {
            "clone_id",
            "worktree_id",
            "device_id",
            "canonical_remote",
        }:
            raise ConfigurationError(f"{label} has unexpected fields")
        clone = {key: _require_string(item, key, label) for key in item}
        if pilot_remote_identity(clone["canonical_remote"])[0] != expected_remote:
            raise ConfigurationError(f"{label} is bound to another repository")
        key = (clone["clone_id"], clone["worktree_id"])
        if key in clone_keys:
            raise ConfigurationError("worker catalog contains duplicate clone/worktree IDs")
        clone_keys.add(key)
        clones.append(clone)

    principals: dict[str, ConstitutionalIdentity] = {}
    human_principals: dict[str, str] = {}
    identities: list[Mapping[str, Any]] = []
    workers: list[WorkerRegistration] = []
    worker_ids: set[str] = set()
    canonical_roles = {
        "proposer",
        "correctness",
        "security",
        "adjudicator",
        "integration",
        "monitor",
        "rollback",
    }
    expected_fields = {
        "human_principal_id",
        "agent_principal_id",
        "delegation_root_id",
        "delegation_lineage",
        "device_id",
        "clone_id",
        "runtime",
        "model",
        "model_family",
        "vendor",
        "roles",
        "worker_id",
        "worker_roles",
        "model_family_verified",
        "available",
    }
    for index, item in enumerate(raw["principals"]):
        label = f"worker catalog principal {index}"
        if not isinstance(item, dict) or set(item) != expected_fields:
            raise ConfigurationError(f"{label} has unexpected fields")
        strings = {
            key: _require_string(item, key, label)
            for key in (
                "human_principal_id",
                "agent_principal_id",
                "delegation_root_id",
                "device_id",
                "clone_id",
                "runtime",
                "model",
                "model_family",
                "vendor",
            )
        }
        try:
            require_canonical_vendor(
                strings["runtime"], strings["model_family"], strings["vendor"]
            )
        except ValueError as exc:
            raise ConfigurationError(f"{label} vendor provenance is invalid") from exc
        lineage = item["delegation_lineage"]
        roles = item["roles"]
        worker_roles = item["worker_roles"]
        if not isinstance(lineage, list) or not all(
            isinstance(value, str) and value and value == value.strip() for value in lineage
        ):
            raise ConfigurationError(f"{label} delegation_lineage is invalid")
        if (
            not isinstance(roles, list)
            or not roles
            or not all(isinstance(value, str) and value in canonical_roles for value in roles)
        ):
            raise ConfigurationError(f"{label} roles are invalid")
        if not isinstance(worker_roles, list) or not all(
            isinstance(value, str) and value in {role.value for role in Role}
            for value in worker_roles
        ):
            raise ConfigurationError(f"{label} worker_roles are invalid")
        if not set(worker_roles) <= set(roles):
            raise ConfigurationError(f"{label} worker roles exceed credential roles")
        if len(set(roles)) != len(roles) or len(set(worker_roles)) != len(worker_roles):
            raise ConfigurationError(f"{label} roles must be unique")
        if not isinstance(item["model_family_verified"], bool) or not isinstance(
            item["available"], bool
        ):
            raise ConfigurationError(f"{label} worker flags must be booleans")
        principal_id = strings["agent_principal_id"]
        if principal_id in principals:
            raise ConfigurationError("worker catalog contains duplicate agent principals")
        constitutional = ConstitutionalIdentity(
            principal_id=principal_id,
            delegation_root_id=strings["delegation_root_id"],
            delegation_lineage=tuple(lineage),
            device_id=strings["device_id"],
            runtime=strings["runtime"],
            model=strings["model"],
            model_family=strings["model_family"],
            roles=frozenset(roles),
            vendor=strings["vendor"],
        )
        principals[principal_id] = constitutional
        human_principals[principal_id] = strings["human_principal_id"]
        identity = constitutional.bind(
            session_id=f"constitutional:{principal_id}",
            credential_id=f"constitutional:{principal_id}",
        )
        worker_id = item["worker_id"]
        if worker_roles:
            if not isinstance(worker_id, str) or not worker_id or worker_id in worker_ids:
                raise ConfigurationError(f"{label} worker_id is missing or duplicated")
            worker_ids.add(worker_id)
            workers.append(
                WorkerRegistration(
                    worker_id=worker_id,
                    identity=identity,
                    roles=frozenset(Role(role) for role in worker_roles),
                    repository_ids=frozenset({EXPECTED_PROJECT_ID}),
                    model_family_verified=item["model_family_verified"],
                    available=item["available"],
                )
            )
        elif worker_id is not None:
            raise ConfigurationError(f"{label} worker_id must be null without worker_roles")
    allowed_families = frozenset(
        worker.identity.model_family for worker in workers if worker.model_family_verified
    )
    return PilotCatalog(
        raw_hash=_canonical_hash(raw),
        clones=tuple(clones),
        coordination_identities=tuple(identities),
        human_principals=human_principals,
        principals=principals,
        workers=tuple(workers),
        allowed_model_families=allowed_families,
        principal_records=tuple(dict(item) for item in raw["principals"]),
    )


def require_provisioned_catalog(store: PostgresStore, catalog: PilotCatalog, *, historical_only: bool = False) -> PilotCatalog:
    """Bind stable catalog identities to the unique current PostgreSQL credential."""

    coordination_identities: list[Mapping[str, Any]] = []
    with store.transaction() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (f"provision:{EXPECTED_PROJECT_ID}",),
        )
        cursor.execute(
            "SELECT organization_id,data FROM audit_events WHERE project_id=%s "
            "AND event_type IN ('pilot.identity_provisioned','pilot.repository_rebound') "
            "ORDER BY sequence DESC LIMIT 1",
            (EXPECTED_PROJECT_ID,),
        )
        row = cursor.fetchone()
        data = row[1] if row is not None else None
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except json.JSONDecodeError as exc:
                raise ConfigurationError(
                    "provisioning audit contains invalid catalog evidence"
                ) from exc
        if (
            row is None
            or row[0] != EXPECTED_ORGANIZATION_ID
            or not isinstance(data, Mapping)
            or data.get("worker_catalog_hash") != catalog.raw_hash
        ):
            raise ConfigurationError(
                "worker catalog lacks an exact constitutional provisioning audit"
            )
        for clone in catalog.clones:
            cursor.execute(
                "SELECT project_id,device_id,worktree_id FROM repository_clones WHERE id=%s",
                (clone["clone_id"],),
            )
            if cursor.fetchone() != (
                EXPECTED_PROJECT_ID,
                clone["device_id"],
                clone["worktree_id"],
            ):
                raise ConfigurationError("worker catalog clone differs from PostgreSQL")
        if historical_only:
            # The immutable provisioning audit binds every constitutional
            # identity in these exact catalog bytes. Source restoration checks
            # them against committed history. No live worker/session credential
            # is admitted or synthesized for the publisher process.
            return catalog
        for principal in catalog.principal_records:
            coordination_identities.append(_require_catalog_principal_row(cursor, principal))
    return PilotCatalog(
        raw_hash=catalog.raw_hash,
        clones=catalog.clones,
        coordination_identities=tuple(coordination_identities),
        human_principals=catalog.human_principals,
        principals=catalog.principals,
        workers=catalog.workers,
        allowed_model_families=catalog.allowed_model_families,
        principal_records=catalog.principal_records,
    )


def _require_catalog_principal_row(
    cursor: Any, principal: Mapping[str, Any]
) -> Mapping[str, Any]:
    principal_id = str(principal["agent_principal_id"])
    cursor.execute(
        "SELECT a.organization_id,a.human_principal_id,a.device_id,a.delegation_root_id,"
        "a.parent_agent_principal_id,a.registered_runtime,a.registered_model_family,a.enabled,"
        "h.disabled_at,d.revoked_at,c.id,c.human_principal_id,c.project_id,"
        "c.delegation_root_id,c.token_session_id,c.roles,c.scope_hash,c.revoked_at,"
        "c.expires_at > clock_timestamp(),s.project_id,s.clone_id,s.agent_principal_id,"
        "s.credential_id,s.runtime,s.model,s.roles,s.stopped_at FROM agent_principals a "
        "JOIN human_principals h ON h.id=a.human_principal_id "
        "JOIN devices d ON d.id=a.device_id "
        "JOIN credentials c ON c.agent_principal_id=a.id "
        "JOIN sessions s ON s.id=c.token_session_id "
        "WHERE a.id=%s AND c.revoked_at IS NULL ORDER BY c.id",
        (principal_id,),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise ConfigurationError("worker catalog principal is absent from PostgreSQL")
    row = rows[0]
    credential_roles = row[15]
    session_roles = row[25]
    if isinstance(credential_roles, str):
        credential_roles = json.loads(credential_roles)
    if isinstance(session_roles, str):
        session_roles = json.loads(session_roles)
    lineage = principal["delegation_lineage"]
    expected_parent = lineage[-1] if lineage else None
    scope = {
        "organization_id": EXPECTED_ORGANIZATION_ID,
        "project_id": EXPECTED_PROJECT_ID,
        "human_principal_id": principal["human_principal_id"],
        "agent_principal_id": principal_id,
        "delegation_root_id": principal["delegation_root_id"],
        "session_id": row[14],
        "credential_id": row[10],
        "roles": principal["roles"],
    }
    expected = (
        EXPECTED_ORGANIZATION_ID,
        principal["human_principal_id"],
        principal["device_id"],
        principal["delegation_root_id"],
        expected_parent,
        principal["runtime"],
        principal["model_family"],
        True,
        None,
        None,
        row[10],
        principal["human_principal_id"],
        EXPECTED_PROJECT_ID,
        principal["delegation_root_id"],
        row[14],
        principal["roles"],
        _canonical_hash(scope),
        None,
        True,
        EXPECTED_PROJECT_ID,
        principal["clone_id"],
        principal_id,
        row[10],
        principal["runtime"],
        principal["model"],
        principal["roles"],
        None,
    )
    observed = tuple((*row[:15], credential_roles, *row[16:25], session_roles, row[26]))
    if observed != expected:
        raise ConfigurationError("worker catalog principal differs from PostgreSQL")
    worker_id = principal["worker_id"]
    if worker_id is None:
        if principal["worker_roles"]:
            raise ConfigurationError("worker catalog principal lacks a worker registration")
    else:
        cursor.execute(
            "SELECT project_id,agent_principal_id,device_id,runtime,model,model_family,roles,"
            "model_family_verified,available FROM worker_registrations WHERE id=%s",
            (worker_id,),
        )
        worker = cursor.fetchone()
        if worker is not None and isinstance(worker[6], str):
            worker = (*worker[:6], json.loads(worker[6]), *worker[7:])
        if worker != (
            EXPECTED_PROJECT_ID,
            principal_id,
            principal["device_id"],
            principal["runtime"],
            principal["model"],
            principal["model_family"],
            principal["worker_roles"],
            principal["model_family_verified"],
            principal["available"],
        ):
            raise ConfigurationError("worker catalog registration differs from PostgreSQL")
    return {
        "agent_principal_id": principal_id,
        "human_principal_id": principal["human_principal_id"],
        "delegation_root_id": principal["delegation_root_id"],
        "device_id": principal["device_id"],
        "credential_id": row[10],
        "roles": principal["roles"],
        "project_ids": [EXPECTED_PROJECT_ID],
    }


class GovernanceBackendFactory:
    def __init__(
        self,
        catalog: PilotCatalog,
        selection_secret: bytes,
        *,
        high_risk_patterns: tuple[str, ...] | None = None,
        assignment_credential_issuer: Callable[[Any, AgentIdentity, datetime], Any] | None = None,
        git_host_gateway: Any | None = None,
        monitor_signal_gateway: Any | None = None,
        worker_attestation_verifier: Any | None = None,
        delivery_gateway: Any | None = None,
        active_binding_signing_key: bytes | None = None,
        autonomous_watcher_principals: tuple[str, ...] | None = None,
        watcher_credential_revoked: Callable[[str], bool] | None = None,
        watcher_credential_current: Callable[[Mapping[str, Any]], bool] | None = None,
        canonical_remote: str,
        context: DeploymentProfile | None = None,
    ) -> None:
        self.context = _context(canonical_remote, context, active=True)
        self.catalog = catalog
        self.selection_secret = selection_secret
        self.high_risk_patterns = high_risk_patterns
        self.assignment_credential_issuer = assignment_credential_issuer
        self.git_host_gateway = git_host_gateway
        self.monitor_signal_gateway = monitor_signal_gateway
        self.worker_attestation_verifier = worker_attestation_verifier
        self.delivery_gateway = delivery_gateway
        self.active_binding_signing_key = active_binding_signing_key
        self.autonomous_watcher_principals = autonomous_watcher_principals
        self.watcher_credential_revoked = watcher_credential_revoked
        self.watcher_credential_current = watcher_credential_current
        # Process-local authority: snapshots may carry this value but cannot
        # choose it. A new factory after restart invalidates all old polls.
        self._watcher_boot_id = uuid.uuid4().hex
        self.canonical_remote = pilot_remote_identity(canonical_remote)[0]
        self.repository_binding_hash = _canonical_hash(
            {
                "project_id": self.context.project_id,
                "git_host_repository_id": self.context.git_host_repository_id,
                "canonical_remote": self.canonical_remote,
                "target_branch": self.context.target_branch,
            }
        )

    def create(self) -> Any:
        _context(self.canonical_remote, self.context, active=True)
        from agentic_task.governance_backend import GovernanceCoordinationBackend

        coordination = InMemoryCoordinationBackend()
        result = coordination.register_repository(
            {
                "request_id": "bootstrap:repository",
                "project_id": self.context.project_id,
                "canonical_remote": self.canonical_remote,
                "git_host_repository_id": self.context.git_host_repository_id,
                "enabled": True,
            }
        )
        if result.get("ok") is not True:
            raise ConfigurationError("could not bootstrap the project-bound backend")
        for index, clone in enumerate(self.catalog.clones):
            request = {
                **clone,
                "request_id": f"bootstrap:clone:{index}",
                "project_id": self.context.project_id,
            }
            if coordination.register_clone(request).get("ok") is not True:
                raise ConfigurationError("could not bootstrap a registered clone")
        for index, identity in enumerate(self.catalog.coordination_identities):
            request = {**identity, "request_id": f"bootstrap:identity:{index}"}
            if coordination.register_identity(request).get("ok") is not True:
                raise ConfigurationError("could not bootstrap a registered identity")
        approval_kwargs: dict[str, Any] = {
            "selection_secret": self.selection_secret,
            "allowed_model_families": self.catalog.allowed_model_families,
        }
        if self.high_risk_patterns is not None:
            approval_kwargs["high_risk_patterns"] = self.high_risk_patterns
        approval = ApprovalEngine(self.catalog.workers, **approval_kwargs)
        return GovernanceCoordinationBackend(
            coordination,
            approval,
            principal_catalog=self.catalog.principals,
            assignment_credential_issuer=self.assignment_credential_issuer,
            submission_verification_gateway=self.git_host_gateway,
            merge_gateway=self.git_host_gateway,
            monitor_signal_gateway=self.monitor_signal_gateway,
            worker_attestation_verifier=self.worker_attestation_verifier,
            delivery_gateway=self.delivery_gateway,
            active_binding_signing_key=self.active_binding_signing_key,
            watcher_boot_id=self._watcher_boot_id,
            autonomous_watcher_principals=self.autonomous_watcher_principals,
            watcher_credential_revoked=self.watcher_credential_revoked,
            watcher_credential_current=self.watcher_credential_current,
        )

    def restore(self, state: Mapping[str, Any]) -> Any:
        _context(self.canonical_remote, self.context, active=True)
        from agentic_task.governance_backend import GovernanceCoordinationBackend

        coordination = state.get("coordination")
        repositories = coordination.get("repositories") if isinstance(coordination, Mapping) else None
        expected = {
            "project_id": self.context.project_id,
            "canonical_remote": normalize_remote(self.context.canonical_remote),
            "git_host_repository_id": self.context.git_host_repository_id,
            "enabled": True,
        }
        if (not isinstance(repositories, Mapping) or set(repositories) != {self.context.project_id}
                or not isinstance(repositories[self.context.project_id], Mapping)
                or any(repositories[self.context.project_id].get(key) != value for key, value in expected.items())
                or repositories[self.context.project_id].get("enabled") is not True):
            raise ConfigurationError("restored repository differs from the selected pilot context")

        return GovernanceCoordinationBackend.from_state(
            state,
            selection_secret=self.selection_secret,
            principal_catalog=self.catalog.principals,
            assignment_credential_issuer=self.assignment_credential_issuer,
            submission_verification_gateway=self.git_host_gateway,
            merge_gateway=self.git_host_gateway,
            monitor_signal_gateway=self.monitor_signal_gateway,
            worker_attestation_verifier=self.worker_attestation_verifier,
            delivery_gateway=self.delivery_gateway,
            active_binding_signing_key=self.active_binding_signing_key,
            watcher_boot_id=self._watcher_boot_id,
            autonomous_watcher_principals=self.autonomous_watcher_principals,
            watcher_credential_revoked=self.watcher_credential_revoked,
            watcher_credential_current=self.watcher_credential_current,
        )


class PilotGitHubMergeGateway:
    """Bind trusted Git evidence and exact-CAS merge to one pilot domain."""

    def __init__(
        self,
        integration: Any,
        *,
        project_id: str,
        git_host_repository_id: str,
        repository: str,
        target_branch: str,
        required_checks: tuple[str, ...],
        policy_version: str,
        policy_commit: str,
        policy_hash: str,
        integration_app_id: int,
        isolated_verification_check: str,
        merge_recovery: Any | None = None,
        context: DeploymentProfile | None = None,
    ) -> None:
        self.context = _context(f"https://github.com/{repository}.git", context, active=True)
        try:
            _, repository_owner, repository_name = pilot_remote_identity(
                f"https://github.com/{repository}.git"
            )
        except ConfigurationError as exc:
            raise ConfigurationError("GitHub gateway configuration exceeds the pilot scope") from exc
        if (
            project_id != self.context.project_id
            or git_host_repository_id != self.context.git_host_repository_id
            or repository != f"{repository_owner}/{repository_name}"
            or target_branch != self.context.target_branch
            or tuple(sorted(required_checks)) != tuple(sorted(self.context.required_check_apps))
            or not policy_version
            or not _SHA_RE.fullmatch(policy_commit)
            or not re.fullmatch(r"[0-9a-f]{64}", policy_hash)
            or not isinstance(integration_app_id, int)
            or isinstance(integration_app_id, bool)
            or integration_app_id <= 0
            or isolated_verification_check != self.context.isolated_verification_check
        ):
            raise ConfigurationError("GitHub gateway configuration exceeds the pilot scope")
        self._integration = integration
        self._project_id = project_id
        self._git_host_repository_id = git_host_repository_id
        self._repository = repository
        self._target_branch = target_branch
        self._required_checks = tuple(sorted(required_checks))
        self._policy_binding = (policy_version, policy_commit, policy_hash)
        self._integration_app_id = integration_app_id
        self._isolated_verification_check = isolated_verification_check
        self._merge_recovery = merge_recovery

    def _require_scope(self, repository_id: str, target_branch: str) -> None:
        if repository_id != self._project_id or target_branch != self._target_branch:
            raise ConfigurationError("GitHub merge request is outside the pilot scope")

    def _require_policy(self, policy_version: str, policy_commit: str, policy_hash: str) -> None:
        if (policy_version, policy_commit, policy_hash) != self._policy_binding:
            raise ConfigurationError("GitHub request uses another protected policy")

    def verify_submission(self, request: Any) -> Any:
        from agentic_task.github_integration import SubmissionVerificationSpec
        from agentic_task.governance_backend import VerifiedSubmissionEvidence

        self._require_scope(request.repository_id, request.target_branch)
        if request.organization_id != EXPECTED_ORGANIZATION_ID:
            raise ConfigurationError("GitHub submission uses another organization")
        self._require_policy(request.policy_version, request.policy_commit, request.policy_hash)
        verified = self._integration.verify_submission(
            SubmissionVerificationSpec(
                repository=self._repository,
                target_branch=self._target_branch,
                base_sha=request.base_sha,
                head_sha=request.head_sha,
                target_sha=request.target_sha,
                required_checks=self._required_checks,
                task_id=request.task_id,
                require_pull_request=True,
                claim_authority=request.claim_authority,
                submission_kind=request.submission_kind,
            )
        )
        verified_checks = set(verified.checks)
        allowed_checks = {*self._required_checks, self._isolated_verification_check}
        required_check_apps = tuple(
            sorted(
                (name, f"github-app:{REQUIRED_GITHUB_CHECK_APPS[name]}")
                for name in self._required_checks
            )
        )
        return VerifiedSubmissionEvidence(
            organization_id=EXPECTED_ORGANIZATION_ID,
            repository_id=self._project_id,
            task_id=request.task_id,
            target_branch=self._target_branch,
            head_sha=verified.head_sha,
            base_sha=verified.base_sha,
            target_sha=verified.target_sha,
            policy_version=request.policy_version,
            changed_paths=verified.paths,
            deterministic_checks_passed=set(self._required_checks) <= verified_checks
            and verified_checks <= allowed_checks,
            verification_evidence={
                "results": list(verified.evidence),
                "metadata": {
                    "source": "github-app",
                    "required_checks": list(verified.checks),
                    "pull_request_number": verified.pull_request_number,
                    "pull_request_node_id": verified.pull_request_node_id,
                },
            },
            goal_contract=verified.goal_contract,
            required_checks=(
                required_check_apps if verified.goal_contract is not None else ()
            ),
            check_results=tuple(
                (name, app_id, verified.head_sha, "success")
                for name, app_id in required_check_apps
            ) if verified.goal_contract is not None else (),
            escalation_reasons=tuple(
                sorted(
                    {
                        *verified.escalation_reasons,
                        *(
                            ("security_or_legal",)
                            if any(
                                is_protected_control_path(path)
                                and path not in set(verified.coordination_metadata_paths)
                                for path in verified.paths
                            )
                            else ()
                        ),
                    }
                )
            ),
            pull_request_number=verified.pull_request_number,
            pull_request_node_id=verified.pull_request_node_id,
            coordination_metadata_paths=verified.coordination_metadata_paths,
            claim_authority=verified.claim_authority,
            submission_kind=verified.submission_kind,
        )

    @staticmethod
    def _full_staging_ref(value: str) -> str:
        return value if value.startswith("refs/heads/") else f"refs/heads/{value}"

    @staticmethod
    def _integration_staging_ref(value: str) -> str:
        return value if value.startswith("refs/heads/") else f"refs/heads/{value}"

    def construct_candidate(self, request: Any) -> Any:
        from agentic_task.github_integration import GitHubTargetMoved, MergeCandidateSpec
        from agentic_task.governance_backend import TargetMovedError, VerifiedMergeCandidate

        self._require_scope(request.repository_id, request.target_branch)
        self._require_policy(request.policy_version, request.policy_commit, request.policy_hash)
        try:
            candidate = self._integration.construct_candidate(
                MergeCandidateSpec(
                    candidate_id=request.candidate_id,
                    repository=self._repository,
                    target_branch=self._target_branch,
                    target_sha=request.target_sha,
                    head_sha=request.head_sha,
                    required_checks=self._required_checks,
                )
            )
        except GitHubTargetMoved as exc:
            raise TargetMovedError(exc.observed_target_sha) from exc
        return VerifiedMergeCandidate(
            candidate_id=candidate.candidate_id,
            repository_id=self._project_id,
            target_branch=candidate.target_branch,
            head_sha=candidate.head_sha,
            target_sha=candidate.target_sha,
            prospective_merge_sha=candidate.prospective_merge_sha,
            prospective_tree_sha=candidate.prospective_tree_sha,
            staging_ref=self._full_staging_ref(candidate.staging_ref),
            checks=self._required_checks,
            evidence=(),
            check_app_ids=tuple(
                sorted(
                    (name, f"github-app:{REQUIRED_GITHUB_CHECK_APPS[name]}")
                    for name in self._required_checks
                )
            ),
        )

    def _staged_candidate(self, candidate: Any) -> Any:
        from agentic_task.github_integration import StagedMergeCandidate

        self._require_scope(candidate.repository_id, candidate.target_branch)
        candidate_checks = getattr(candidate, "checks", None)
        if candidate_checks is None:
            candidate_checks = getattr(candidate, "required_checks", None)
        if candidate_checks is None:
            candidate_checks = tuple(
                name for name, _app_id in getattr(candidate, "required_check_apps", ())
            )
        if tuple(candidate_checks or ()) != self._required_checks:
            raise ConfigurationError("GitHub candidate checks do not match pilot policy")
        return StagedMergeCandidate(
            candidate_id=candidate.candidate_id,
            repository=self._repository,
            target_branch=self._target_branch,
            target_sha=candidate.target_sha,
            head_sha=candidate.head_sha,
            prospective_merge_sha=candidate.prospective_merge_sha,
            prospective_tree_sha=candidate.prospective_tree_sha,
            staging_ref=self._integration_staging_ref(candidate.staging_ref),
            required_checks=self._required_checks,
        )

    def verify_candidate(self, candidate: Any) -> Any:
        from agentic_task.github_integration import GitHubTargetMoved
        from agentic_task.governance_backend import TargetMovedError, VerifiedMergeCandidate

        staged = self._staged_candidate(candidate)
        try:
            checks = self._integration.verify_candidate(staged)
        except GitHubTargetMoved as exc:
            raise TargetMovedError(exc.observed_target_sha) from exc
        expected_checks = {name: "success" for name in self._required_checks}
        allowed_checks = {
            **expected_checks,
            self._isolated_verification_check: "success",
        }
        if not isinstance(checks, Mapping) or dict(checks) not in (
            expected_checks,
            allowed_checks,
        ):
            raise ConfigurationError("GitHub candidate verification returned incomplete evidence")
        check_app_ids = {
            **REQUIRED_GITHUB_CHECK_APPS,
            self._isolated_verification_check: self._integration_app_id,
        }
        return VerifiedMergeCandidate(
            candidate_id=candidate.candidate_id,
            repository_id=self._project_id,
            target_branch=candidate.target_branch,
            head_sha=candidate.head_sha,
            target_sha=candidate.target_sha,
            prospective_merge_sha=candidate.prospective_merge_sha,
            prospective_tree_sha=candidate.prospective_tree_sha,
            staging_ref=self._full_staging_ref(candidate.staging_ref),
            checks=self._required_checks,
            evidence=(
                f"github-staging-ref:{self._full_staging_ref(candidate.staging_ref)}",
                *(f"github-check:{name}:app:{check_app_ids[name]}:success" for name in checks),
            ),
            check_app_ids=tuple(
                sorted(
                    (name, f"github-app:{REQUIRED_GITHUB_CHECK_APPS[name]}")
                    for name in self._required_checks
                )
            ),
            check_results=tuple(
                sorted(
                    (
                        name,
                        f"github-app:{REQUIRED_GITHUB_CHECK_APPS[name]}",
                        candidate.prospective_merge_sha,
                        "success",
                    )
                    for name in self._required_checks
                )
            ),
        )

    def publish_worker_verification(self, candidate: Any, verification: Any) -> bool:
        staged = self._staged_candidate(candidate)
        return bool(
            self._integration.publish_isolated_verification(
                staged,
                producer_id=verification.producer_id,
                output_sha256=verification.output_sha256,
                signature=verification.signature,
            )
        )

    def verify_monitor_signal(self, request: Any) -> Any:
        from agentic_task.github_integration import PostMergeSignalSpec
        from agentic_task.governance_backend import VerifiedMonitorSignal

        self._require_scope(request.project_id, request.target_branch)
        if request.organization_id != EXPECTED_ORGANIZATION_ID:
            raise ConfigurationError("GitHub monitor request uses another organization")
        self._require_policy(
            request.policy_version,
            request.policy_commit,
            request.policy_hash,
        )
        claimed_signal = getattr(request.claimed_signal, "value", None)
        verified = self._integration.verify_post_merge_signal(
            PostMergeSignalSpec(
                merge_id=request.merge_id,
                repository=self._repository,
                target_branch=self._target_branch,
                previous_target_sha=request.previous_target_sha,
                merge_commit_sha=request.merge_commit_sha,
                required_checks=self._required_checks,
                claimed_signal=claimed_signal,
            )
        )
        if (
            verified.merge_id != request.merge_id
            or verified.repository != self._repository
            or verified.target_branch != self._target_branch
            or verified.previous_target_sha != request.previous_target_sha
            or verified.merge_commit_sha != request.merge_commit_sha
            or verified.signal != claimed_signal
        ):
            raise ConfigurationError("GitHub monitor evidence changed the service-owned subject")
        return VerifiedMonitorSignal(
            organization_id=EXPECTED_ORGANIZATION_ID,
            project_id=self._project_id,
            submission_id=request.submission_id,
            merge_id=request.merge_id,
            target_branch=self._target_branch,
            previous_target_sha=request.previous_target_sha,
            head_sha=request.head_sha,
            merge_commit_sha=request.merge_commit_sha,
            policy_version=request.policy_version,
            policy_commit=request.policy_commit,
            policy_hash=request.policy_hash,
            signal=request.claimed_signal,
            evidence=tuple(verified.evidence),
        )

    def observe_merge(
        self, *, project_id: str, subject: Any, guard: Callable[[], None],
    ) -> Any:
        """Read historical evidence under separately checked current authority."""

        from agentic_task.github_integration import (
            HistoricalMergeObservation, HistoricalMergeSubject,
        )

        if not isinstance(subject, HistoricalMergeSubject):
            raise ConfigurationError("historical merge subject is invalid")
        self._require_scope(project_id, subject.target_branch)
        if (
            subject.repository != self._repository
            or str(subject.repository_id) != self._git_host_repository_id
        ):
            raise ConfigurationError("historical merge repository is outside the pilot scope")
        observed = self._integration.observe_merge(subject, guard=guard)
        if not isinstance(observed, HistoricalMergeObservation) or observed.subject != subject:
            raise ConfigurationError("historical merge observation changed the service subject")
        return observed

    def merge(self, request: Any) -> Any:
        from agentic_task.github_integration import GitHubTargetMoved
        from agentic_task.governance_backend import MergeExecutionResult, TargetMovedError

        self._require_scope(request.repository_id, request.target_branch)
        self._require_policy(request.policy_version, request.policy_commit, request.policy_hash)
        required_apps = tuple(
            sorted(
                (name, f"github-app:{REQUIRED_GITHUB_CHECK_APPS[name]}")
                for name in self._required_checks
            )
        )
        required_json = json.dumps(
            [list(item) for item in required_apps],
            sort_keys=True,
            separators=(",", ":"),
        )
        expected_results = tuple(
            sorted(
                (name, app_id, request.prospective_merge_sha, "success")
                for name, app_id in required_apps
            )
        )
        try:
            observed_claim_authority_sha256 = claim_authority_digest(
                request.claim_authority
            )
        except (ClaimAuthorityError, TypeError) as exc:
            raise ConfigurationError("GitHub claim authority is malformed") from exc
        if (
            tuple(sorted(request.required_check_apps)) != required_apps
            or request.required_ci_sha256 != hashlib.sha256(required_json.encode()).hexdigest()
            or tuple(sorted(request.successful_check_results)) != expected_results
            or request.reviewer_system_policy_version
            != REVIEWER_SYSTEM_POLICY_VERSION
            or request.reviewer_system_policy_sha256
            != REVIEWER_SYSTEM_POLICY_SHA256
            or request.submission_kind not in {"implementation", "task_proposal"}
            or tuple(request.coordination_metadata_paths)
            not in {(), (f".agents/tasks/{request.task_id}.json",)}
            or (
                request.submission_kind == "task_proposal"
                and tuple(request.coordination_metadata_paths)
                != (f".agents/tasks/{request.task_id}.json",)
            )
            or request.claim_authority_sha256 != observed_claim_authority_sha256
        ):
            raise ConfigurationError("GitHub merge checks do not match verified pilot checks")
        if request.coordination_metadata_paths:
            metadata_verifier = (
                self._integration.verify_task_proposal_metadata
                if request.submission_kind == "task_proposal"
                else self._integration.verify_task_coordination_metadata
            )
            task_metadata = metadata_verifier(
                repository=self._repository,
                task_id=request.task_id,
                head_sha=request.head_sha,
                base_sha=request.target_sha,
                claim_authority=request.claim_authority,
            )
            if (
                task_metadata.get("path") != request.coordination_metadata_paths[0]
                or task_metadata.get("goal_sha256") != request.goal_sha256
                or task_metadata.get("escalation_reasons") != []
            ):
                raise ConfigurationError(
                    "GitHub task coordination metadata changed before merge"
                )
        candidate = self._staged_candidate(request)
        armed_attempts: list[Any] = []

        def arm_effect() -> None:
            if self._merge_recovery is None:
                attempt = None
            else:
                attempt = self._merge_recovery.arm(request)
                if not attempt.may_execute:
                    raise ConfigurationError(
                        "GitHub merge attempt already exists and requires observation"
                    )
                armed_attempts.append(attempt)
                self._merge_recovery.require_execution_authority(attempt)
            guard = request.pre_cas_guard
            if not callable(guard):
                if attempt is not None:
                    raise ConfigurationError(
                        "merge recovery requires a current pre-CAS authority guard"
                    )
                return
            guard()

        try:
            observed_target = self._integration.observe_target(
                repository=self._repository,
                target_branch=self._target_branch,
            )
            if observed_target == request.target_sha:
                pull = self._integration.resolve_pull_request_subject(
                    head_sha=request.head_sha,
                    base_sha=request.target_sha,
                    target_branch=request.target_branch,
                )
            elif observed_target == request.prospective_merge_sha:
                pull = self._integration.resolve_merged_pull_request_subject(
                    head_sha=request.head_sha,
                    target_branch=request.target_branch,
                    pull_request_number=request.pull_request_number,
                    pull_request_node_id=request.pull_request_node_id,
                    merge_commit_sha=request.prospective_merge_sha,
                )
            else:
                raise GitHubTargetMoved(observed_target)
            if (
                pull.get("number") != request.pull_request_number
                or pull.get("node_id") != request.pull_request_node_id
            ):
                raise ConfigurationError("GitHub pull request changed before merge")
            # This call is the atomic revalidation boundary. It rechecks the
            # candidate identity, app-bound checks and protected ref around the
            # compare-and-swap, and safely recognizes a previously applied SHA.
            merge_options = {
                "pull_request_number": request.pull_request_number,
                "pull_request_node_id": request.pull_request_node_id,
            }
            if self._merge_recovery is not None or callable(request.pre_cas_guard):
                merge_options["before_cas"] = arm_effect
            merge_commit = self._integration.merge(candidate, **merge_options)
        except GitHubTargetMoved as exc:
            raise TargetMovedError(exc.observed_target_sha) from exc
        if merge_commit != request.prospective_merge_sha:
            raise ConfigurationError("GitHub returned a merge outside the authorized SHA")
        if self._merge_recovery is not None:
            attempt = (
                armed_attempts[0]
                if armed_attempts
                else self._merge_recovery.existing(request.authorization_id)
            )
            self._merge_recovery.mark_returned(attempt)
        return MergeExecutionResult(
            observed_head_sha=request.head_sha,
            observed_target_sha=request.target_sha,
            merge_commit_sha=merge_commit,
            goal_sha256=request.goal_sha256,
            policy_commit=request.policy_commit,
            policy_hash=request.policy_hash,
            required_ci_sha256=request.required_ci_sha256,
            required_check_apps=required_apps,
            successful_check_results=expected_results,
            pull_request_number=request.pull_request_number,
            pull_request_node_id=request.pull_request_node_id,
            reviewer_system_policy_version=request.reviewer_system_policy_version,
            reviewer_system_policy_sha256=request.reviewer_system_policy_sha256,
            task_id=request.task_id,
            coordination_metadata_paths=request.coordination_metadata_paths,
            claim_authority_sha256=request.claim_authority_sha256,
            submission_kind=request.submission_kind,
        )


def _positive_integer(environment: Mapping[str, str], name: str) -> int:
    try:
        value = int(environment.get(name, ""))
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise ConfigurationError(f"{name} must be a positive integer")
    return value


def build_github_merge_gateway(
    environment: Mapping[str, str], policy_evidence: Mapping[str, Any],
    *, merge_recovery: Any | None = None, context: DeploymentProfile | None = None,
) -> PilotGitHubMergeGateway:
    """Construct Git-host authority only from the active pilot's explicit config."""

    context = _context(policy_evidence.get("canonical_remote"), context, active=True)
    _require_database_registration_scope({**policy_evidence, "enabled": True}, context=context)
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

    from agentic_task.github_app import GitHubAppTransport
    from agentic_task.github_integration import GitHubIntegration

    private_key = _read_secret(
        environment, "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", minimum_bytes=256
    )
    integration_app_id = _positive_integer(environment, "AGENTIC_GITHUB_APP_ID")
    _, repository_owner, repository_name = pilot_remote_identity(
        policy_evidence.get("canonical_remote")
    )
    repository_full_name = f"{repository_owner}/{repository_name}"
    try:
        parsed_key = serialization.load_pem_private_key(private_key, password=None)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("GitHub App private-key file is not a valid PEM key") from exc
    if not isinstance(parsed_key, RSAPrivateKey):
        raise ConfigurationError("GitHub App private-key file must contain an RSA key")
    transport = GitHubAppTransport(
        owner=repository_owner,
        repository=repository_name,
        repository_id=int(context.git_host_repository_id),
        protected_branch=context.target_branch,
        app_id=integration_app_id,
        installation_id=_positive_integer(environment, "AGENTIC_GITHUB_INSTALLATION_ID"),
        private_key_pem=private_key,
        governance_check=context.governance_check,
        isolated_verification_check=context.isolated_verification_check,
    )
    return PilotGitHubMergeGateway(
        GitHubIntegration(
            transport,
            required_check_apps=context.required_check_apps,
            integration_app_id=integration_app_id,
            governance_check=context.governance_check,
            isolated_verification_check=context.isolated_verification_check,
        ),
        project_id=context.project_id,
        git_host_repository_id=context.git_host_repository_id,
        repository=repository_full_name,
        target_branch=context.target_branch,
        required_checks=tuple(context.required_check_apps),
        policy_version=str(policy_evidence.get("policy_version", "")),
        policy_commit=str(policy_evidence.get("policy_commit", "")),
        policy_hash=str(policy_evidence.get("policy_hash", "")),
        integration_app_id=integration_app_id,
        isolated_verification_check=context.isolated_verification_check,
        merge_recovery=merge_recovery,
        context=context,
    )


def build_worker_attestation_verifier(
    environment: Mapping[str, str],
    policy: Mapping[str, Any],
    key: bytes,
) -> Any:
    """Bind the service verifier to one protected runner artifact and command."""

    from agentic_task.attestation import HMACWorkerAttestor

    attestation = policy.get("worker_attestation")
    if not isinstance(attestation, Mapping) or set(attestation) != {
        "producer_id",
        "image_digest",
        "command_sha256",
    }:
        raise ConfigurationError("protected policy lacks exact worker attestation binding")
    producer_id = environment.get("AGENTIC_WORKER_ATTESTATION_PRODUCER_ID", "")
    image_reference = environment.get("AGENTIC_WORKER_VERIFICATION_IMAGE", "")
    command_json = environment.get("AGENTIC_WORKER_VERIFICATION_COMMAND_JSON", "")
    image_name, separator, image_hash = image_reference.rpartition("@sha256:")
    if (
        not producer_id
        or producer_id != producer_id.strip()
        or len(producer_id) > 128
        or any(ord(character) < 0x21 or ord(character) > 0x7E for character in producer_id)
        or not separator
        or not image_name
        or len(image_reference) > 512
        or any(ord(character) < 0x21 or ord(character) > 0x7E for character in image_reference)
        or _HASH_RE.fullmatch(image_hash) is None
    ):
        raise ConfigurationError("worker attestation producer or image configuration is invalid")
    try:
        command = json.loads(command_json)
    except json.JSONDecodeError as exc:
        raise ConfigurationError("worker verification command must be a JSON array") from exc
    if (
        not isinstance(command, list)
        or not 1 <= len(command) <= 64
        or not all(
            isinstance(argument, str)
            and argument
            and len(argument) <= 1024
            and argument == argument.strip()
            and all(ord(character) >= 0x20 and ord(character) != 0x7F for character in argument)
            for argument in command
        )
    ):
        raise ConfigurationError("worker verification command is invalid")
    configured_image_digest = f"sha256:{image_hash}"
    configured_command_hash = _canonical_hash(command)
    if (
        attestation.get("image_digest") == "sha256:" + "0" * 64
        or attestation.get("command_sha256") == "0" * 64
    ):
        raise ConfigurationError("protected worker attestation policy still contains placeholders")
    if (
        attestation.get("producer_id") != producer_id
        or attestation.get("image_digest") != configured_image_digest
        or attestation.get("command_sha256") != configured_command_hash
    ):
        raise ConfigurationError("worker attestation configuration differs from protected policy")
    try:
        return HMACWorkerAttestor(
            key,
            producer_id=producer_id,
            image_digest=configured_image_digest,
            command_sha256=configured_command_hash,
        )
    except ValueError as exc:
        raise ConfigurationError("worker attestation verifier configuration is invalid") from exc


def assignment_credential_issuer(
    signing_key: bytes,
    catalog: PilotCatalog,
    *, context: DeploymentProfile = PILOT_BOOTSTRAP,
) -> Callable[[Any, AgentIdentity, datetime], Any]:
    """Create the canonical short-lived issuer without persisting raw tokens."""

    _context(context.canonical_remote, context, active=True)

    def encode(assignment: Any, actor: AgentIdentity, issued_epoch: int,
               expiry_epoch: int, credential_id: str) -> Any:
        from agentic_task.governance_backend import IssuedAssignmentCredential

        human_principal_id = catalog.human_principals.get(actor.principal_id)
        if human_principal_id is None:
            raise ConfigurationError("assignment actor has no provisioned human principal")
        ttl_seconds = expiry_epoch - issued_epoch
        if not 0 < ttl_seconds <= 3600:
            raise ConfigurationError("assignment credential lifetime is invalid")
        token = CredentialIssuer(signing_key, clock=lambda: float(issued_epoch)).issue(
            organization_id=context.organization_id,
            project_id=context.project_id,
            human_principal_id=human_principal_id,
            agent_principal_id=actor.principal_id,
            delegation_root_id=actor.delegation_root_id,
            session_id=actor.session_id,
            roles=[assignment.role.value],
            ttl_seconds=ttl_seconds,
            credential_id=credential_id,
            submission_id=assignment.submission_id,
            assignment_id=assignment.assignment_id,
        )
        return IssuedAssignmentCredential(
            token=token,
            credential_id=credential_id,
            expires_at=datetime.fromtimestamp(expiry_epoch, timezone.utc),
        )

    def issue(assignment: Any, actor: AgentIdentity, now: datetime) -> Any:
        issued_epoch = int(now.timestamp())
        return encode(assignment, actor, issued_epoch,
                      min(issued_epoch + 3600, int(assignment.expires_at.timestamp())), str(uuid.uuid4()))

    def replay(assignment: Any, actor: AgentIdentity, record: Mapping[str, Any],
               credential_id: str, now: datetime) -> Any:
        # Reconstruct the original bytes. This does not extend a grant or change
        # its identity; the backend checks the persisted token hash as well.
        issued = datetime.fromisoformat(record["issued_at"].replace("Z", "+00:00"))
        expires = datetime.fromisoformat(record["expires_at"].replace("Z", "+00:00"))
        if (issued.tzinfo is None or expires.tzinfo is None
                or not issued <= now < expires <= assignment.expires_at):
            raise ConfigurationError("assignment credential replay is outside its original lifetime")
        return encode(assignment, actor, int(issued.timestamp()), int(expires.timestamp()), credential_id)

    issue.replay = replay
    return issue


def assignment_aware_revocation_check(
    store: PostgresStore,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> Callable[[str], bool]:
    """Fail closed while accepting atomically snapshotted assignment credentials."""

    def is_revoked(credential_id: str) -> bool:
        try:
            with store.transaction() as cursor:
                cursor.execute(
                    "SELECT revoked_at IS NOT NULL, expires_at <= clock_timestamp() "
                    "FROM credentials WHERE id = %s",
                    (credential_id,),
                )
                row = cursor.fetchone()
            if row is not None:
                return bool(row[0]) or bool(row[1])
            from agentic_task.session_persistence import read_head, record as indexed_record

            with store.transaction() as cursor:
                head = read_head(cursor, EXPECTED_PROJECT_ID)
                record = (
                    indexed_record(cursor, EXPECTED_PROJECT_ID, "assignment_credentials", credential_id)
                    if head is not None else None
                )
            if head is None:
                snapshot = store.latest_snapshot(EXPECTED_PROJECT_ID)
                if not isinstance(snapshot, Mapping):
                    return True
                backend_state = snapshot.get("backend")
                if not isinstance(backend_state, Mapping):
                    return True
                credentials = backend_state.get("assignment_credentials")
                if not isinstance(credentials, Mapping):
                    return True
                record = credentials.get(credential_id)
            if not isinstance(record, Mapping) or record.get("revoked_at") is not None:
                return True
            parent_credential_id = record.get("parent_credential_id")
            if not isinstance(parent_credential_id, str) or not parent_credential_id:
                return True
            with store.transaction() as cursor:
                cursor.execute(
                    "SELECT c.agent_principal_id,c.delegation_root_id,c.token_session_id,"
                    "(c.revoked_at IS NOT NULL OR c.expires_at <= clock_timestamp()),"
                    "a.enabled,h.disabled_at,d.revoked_at,s.stopped_at,s.credential_id "
                    "FROM credentials c JOIN agent_principals a ON a.id=c.agent_principal_id "
                    "JOIN human_principals h ON h.id=c.human_principal_id "
                    "JOIN devices d ON d.id=a.device_id "
                    "JOIN sessions s ON s.id=c.token_session_id WHERE c.id=%s",
                    (parent_credential_id,),
                )
                parent = cursor.fetchone()
            if parent is None or (
                parent[0] != record.get("agent_principal_id")
                or parent[1] != record.get("delegation_root_id")
                or parent[2] != record.get("session_id")
                or parent[3] is True
                or parent[4] is not True
                or parent[5] is not None
                or parent[6] is not None
                or parent[7] is not None
                or parent[8] != parent_credential_id
            ):
                return True
            expires_at = record.get("expires_at")
            if not isinstance(expires_at, str):
                return True
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            now = clock()
            if now.tzinfo is None or now.utcoffset() is None:
                return True
            return expiry <= now.astimezone(timezone.utc)
        except Exception:
            return True

    return is_revoked


class PostgresSnapshotBackend:
    """Serialize every authoritative operation in one PostgreSQL transaction."""

    STATE_VERSION = "2"

    def __init__(
        self,
        store: PostgresStore,
        project_id: str,
        factory: GovernanceBackendFactory,
        *,
        credential_authority: PostgresCredentialAuthority | None = None,
        indexed_sessions: bool = False,
        merge_recovery: Any | None = None,
        policy_evidence_resolver: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        self._store = store
        self._project_id = project_id
        self._factory = factory
        self._credential_authority = credential_authority
        from agentic_task.publication import PublicationJobs

        self._publications = PublicationJobs(store, project_id)
        self._merge_recovery = merge_recovery
        self._policy_evidence_resolver = policy_evidence_resolver
        self._indexed_sessions = None
        if indexed_sessions:
            from agentic_task.session_persistence import IndexedSessionPersistence

            self._indexed_sessions = IndexedSessionPersistence(self)

    def _load(self, snapshot: Mapping[str, Any] | None) -> Any:
        if snapshot is None:
            return self._factory.create()
        if (
            snapshot.get("state_version") != self.STATE_VERSION
            or snapshot.get("worker_catalog_hash") != self._factory.catalog.raw_hash
            or snapshot.get("repository_binding_hash")
            != self._factory.repository_binding_hash
            or not isinstance(snapshot.get("backend"), Mapping)
        ):
            raise ConfigurationError("persistent backend state is incompatible with provisioning")
        return self._factory.restore(snapshot["backend"])

    def _dump(self, backend: Any) -> dict[str, Any]:
        return {
            "state_version": self.STATE_VERSION,
            "worker_catalog_hash": self._factory.catalog.raw_hash,
            "repository_binding_hash": self._factory.repository_binding_hash,
            "backend": backend.export_state(),
        }

    def capabilities(self) -> Mapping[str, Any]:
        if self._indexed_sessions is not None:
            return self._indexed_sessions.invoke("capabilities", {})
        backend = self._load(self._store.latest_snapshot(self._project_id))
        return backend.capabilities()

    def read_publication_context(self, reader: Callable[..., Any]) -> Any:
        """Internal service-only committed read. Not an authenticated RPC op."""
        from agentic_task.postgres import lock_project

        with self._store.transaction() as cursor:
            lock_project(cursor, self._project_id)
            if self._indexed_sessions is not None:
                backend = self._indexed_sessions.read_backend(cursor)
            else:
                cursor.execute(
                    "SELECT state FROM coordination_snapshots WHERE project_id=%s "
                    "ORDER BY sequence DESC LIMIT 1", (self._project_id,),
                )
                row = cursor.fetchone()
                state = json.loads(row[0]) if row and isinstance(row[0], str) else row[0] if row else None
                backend = self._load(state) if state is not None else None
            return reader(cursor, backend)

    def backfill_publications(self) -> None:
        self.read_publication_context(self._publications.materialize)

    def settle_merge_recovery(
        self,
        source: Mapping[str, Any],
        observation: Any,
        *,
        service_identity: str,
        settled_at: datetime,
        policy_evidence: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Persist an observed outcome through the normal project lock domain."""

        if self._indexed_sessions is not None:
            return self._indexed_sessions.settle_merge_recovery(
                source,
                observation,
                service_identity=service_identity,
                settled_at=settled_at,
                policy_evidence=policy_evidence,
            )

        if self._merge_recovery is None:
            raise RuntimeError("merge_recovery_disabled")

        def authorize(cursor: Any, snapshot: Mapping[str, Any] | None) -> None:
            current = self._load(snapshot)
            checked = self._merge_recovery.authorize_current(
                cursor,
                current,
                str(source.get("authorization_id", "")),
                policy_evidence,
            )
            config, committed, _, recorded = checked
            if (
                config.service_identity != service_identity
                or committed != source
                or recorded != observation
            ):
                raise RuntimeError("merge_recovery_settlement_authority_changed")

        def mutation(snapshot: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], Any]:
            backend = self._load(snapshot)
            result = backend.reconcile_observed_merge(
                source,
                observation,
                service_identity=service_identity,
                settled_at=settled_at,
            )
            return self._dump(backend), result

        def projection(cursor: Any, snapshot: Mapping[str, Any], result: Any) -> None:
            self._project_publications(
                cursor, self._load(snapshot), "merge_recovery", {}, result
            )

        return self._store.mutate_snapshot(
            self._project_id,
            mutation,
            authorize=authorize,
            project_result=projection,
        )

    def _project_publications(self, cursor: Any, backend: Any, operation: str,
                              request: Mapping[str, Any], result: Any) -> None:
        self._publications.materialize(cursor, backend)
        if self._merge_recovery is not None:
            self._merge_recovery.materialize(cursor, backend)
        if operation == "approval_status" and result.get("ok") is True:
            result["publications"] = self._publications.status(cursor, request["submission_id"])
            if self._merge_recovery is not None:
                result["merge_recovery"] = self._merge_recovery.status(
                    cursor, request["submission_id"]
                )

    def invoke_authenticated(
        self, operation: str, request: Mapping[str, Any], claims: CredentialClaims,
    ) -> Mapping[str, Any]:
        # Claims travel separately: persisted idempotency fingerprints stay stable.
        return self._invoke(operation, request, claims=claims)

    def _invoke(
        self, operation: str, request: Mapping[str, Any],
        *, claims: CredentialClaims | None = None,
    ) -> Mapping[str, Any]:
        if operation not in OPERATION_PATHS:
            raise AttributeError(operation)
        if self._credential_authority is not None and claims is None:
            raise CredentialError("authenticated credentials required")
        if self._indexed_sessions is not None:
            return self._indexed_sessions.invoke(operation, request, claims)
        pre_cas: dict[str, Callable[[], Any]] = {}

        def authorize(
            cursor: Any, snapshot: Mapping[str, Any] | None
        ) -> None:
            if self._credential_authority is not None:
                assert claims is not None
                self._credential_authority.require_current(
                    cursor, snapshot, claims
                )

            def current() -> Mapping[str, Any]:
                if self._credential_authority is not None:
                    assert claims is not None
                    self._credential_authority.require_current(
                        cursor, snapshot, claims
                    )
                if self._policy_evidence_resolver is not None:
                    evidence: Mapping[str, Any] = self._policy_evidence_resolver()
                else:
                    candidate = request.get("_service_policy_evidence")
                    evidence = candidate if isinstance(candidate, Mapping) else {}
                if self._credential_authority is not None:
                    assert claims is not None
                    self._credential_authority.require_current(
                        cursor, snapshot, claims
                    )
                return evidence

            pre_cas["guard"] = current

            def final() -> None:
                if self._credential_authority is not None:
                    assert claims is not None
                    self._credential_authority.require_current(
                        cursor, snapshot, claims
                    )

            pre_cas["final_guard"] = final

        def mutation(snapshot: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], Any]:
            backend = self._load(snapshot)
            if "guard" in pre_cas:
                backend._service_pre_cas_guard = pre_cas["guard"]
                backend._service_final_cas_guard = pre_cas["final_guard"]
            result = getattr(backend, operation)(request)
            return self._dump(backend), result

        def projection(cursor: Any, snapshot: Mapping[str, Any], result: Any) -> None:
            self._project_publications(cursor, self._load(snapshot), operation, request, result)

        if (
            self._credential_authority is not None
            or self._policy_evidence_resolver is not None
        ):
            return self._store.mutate_snapshot(
                self._project_id,
                mutation,
                authorize=authorize,
                project_result=projection,
            )
        return self._store.mutate_snapshot(self._project_id, mutation, project_result=projection)

    def __getattr__(self, name: str) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
        if name not in OPERATION_PATHS:
            raise AttributeError(name)
        return lambda request: self._invoke(name, request)


class HealthcheckApp:
    """Minimal unauthenticated readiness probe around authenticated ASGI routes."""

    def __init__(self, app: Any, store: PostgresStore) -> None:
        self._app = app
        self._store = store

    async def __call__(self, scope: Mapping[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") != "/healthz":
            await self._app(scope, receive, send)
            return
        if scope.get("method") != "GET":
            await self._respond(send, 405, b'{"status":"method_not_allowed"}')
            return
        try:
            with self._store.transaction() as cursor:
                cursor.execute("SELECT 1")
                row = cursor.fetchone()
            healthy = row is not None and int(row[0]) == 1
        except Exception:
            healthy = False
        if healthy:
            await self._respond(send, 200, b'{"status":"ok"}')
        else:
            await self._respond(send, 503, b'{"status":"unavailable"}')

    @staticmethod
    async def _respond(send: Any, status: int, body: bytes) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})


def _listen_configuration(environment: Mapping[str, str]) -> tuple[str, int, str]:
    host = environment.get("AGENTIC_BIND_HOST", "127.0.0.1")
    try:
        if host != "localhost":
            ipaddress.ip_address(host)
    except ValueError as exc:
        raise ConfigurationError("AGENTIC_BIND_HOST must be localhost or an explicit IP") from exc
    try:
        port = int(environment.get("AGENTIC_BIND_PORT", "8080"))
    except ValueError as exc:
        raise ConfigurationError("AGENTIC_BIND_PORT must be an integer") from exc
    if not 1 <= port <= 65535:
        raise ConfigurationError("AGENTIC_BIND_PORT is outside the valid range")
    log_level = environment.get("AGENTIC_LOG_LEVEL", "info")
    if log_level not in {"critical", "error", "warning", "info", "debug"}:
        raise ConfigurationError("AGENTIC_LOG_LEVEL is invalid")
    return host, port, log_level


def build_application(environment: Mapping[str, str] = os.environ, *, context: DeploymentProfile | None = None) -> HealthcheckApp:
    if context is not None:
        _context(context.canonical_remote, context, active=True)
    if environment.get("AGENTIC_DB_USER") != "agentic_runtime":
        raise ConfigurationError("governance service requires the restricted database role")
    store = PostgresStore(database_dsn(environment))
    with store.transaction() as cursor:
        cursor.execute(
            "SELECT rolname,rolsuper,rolcreaterole,rolcreatedb,rolreplication,rolbypassrls,"
            "rolcanlogin,rolinherit FROM pg_roles WHERE rolname=current_user"
        )
        runtime_role = cursor.fetchone()
    if runtime_role != (
        "agentic_runtime",
        False,
        False,
        False,
        False,
        False,
        True,
        False,
    ):
        raise ConfigurationError("governance database role is not restricted exactly")
    require_runtime_database_privileges(store)
    template = load_registration(_required_path(environment, "AGENTIC_REGISTRATION_FILE"))
    registration = (
        require_existing_registration(store, template)
        if context is None
        else require_existing_registration(store, template, context=context)
    )
    context = _context(registration["canonical_remote"], context, active=True)
    policy_evidence_key = _read_secret(
        environment, "AGENTIC_POLICY_EVIDENCE_KEY_FILE", minimum_bytes=32
    )
    bundle_path = _required_path(environment, "AGENTIC_POLICY_BUNDLE_FILE")
    configured_integration_app_id = (
        _positive_integer(environment, "AGENTIC_GITHUB_APP_ID")
        if registration.get("enabled") is True
        else None
    )
    evidence, policy = derive_policy_evidence(
        bundle_path,
        registration,
        policy_evidence_key,
        expected_integration_app_id=configured_integration_app_id,
        context=context,
    )
    resolve_policy_evidence = policy_evidence_resolver(
        store,
        bundle_path,
        policy_evidence_key,
        expected_integration_app_id=configured_integration_app_id,
        context=context,
        allow_active=evidence.get("active") is True,
    )
    catalog = load_worker_catalog(
        _required_path(environment, "AGENTIC_WORKER_CATALOG_FILE"),
        canonical_remote=str(registration["canonical_remote"]),
    )
    if evidence.get("active") is True:
        catalog = require_provisioned_catalog(
            store,
            catalog,
            historical_only=environment.get("AGENTIC_PROCESS_MODE")
            in {"dispatch-comments", "dispatch-merges"},
        )
    signing_key = _read_secret(environment, "AGENTIC_SIGNING_KEY_FILE", minimum_bytes=32)
    selection_secret = _read_secret(environment, "AGENTIC_SELECTION_SECRET_FILE", minimum_bytes=32)
    worker_attestation_key = (
        _read_secret(environment, "AGENTIC_WORKER_ATTESTATION_KEY_FILE", minimum_bytes=32)
        if evidence.get("active") is True
        else None
    )
    authority_secrets = {signing_key, selection_secret, policy_evidence_key}
    if worker_attestation_key is not None:
        authority_secrets.add(worker_attestation_key)
    if len(authority_secrets) != (4 if worker_attestation_key is not None else 3):
        raise ConfigurationError("service authority secrets must be pairwise distinct")
    high_risk_patterns: tuple[str, ...] | None = None
    if policy is not None:
        risk_tiers = policy.get("risk_tiers", {})
        if isinstance(risk_tiers, Mapping):
            high_risk = risk_tiers.get("security_governance", {})
            if isinstance(high_risk, Mapping) and isinstance(high_risk.get("paths"), list):
                high_risk_patterns = tuple(str(path) for path in high_risk["paths"])
    from agentic_task.merge_recovery import MergeRecoveryRegistry

    merge_recovery = MergeRecoveryRegistry(store, context.project_id)
    git_host_gateway = (
        build_github_merge_gateway(
            environment, evidence, merge_recovery=merge_recovery, context=context,
        )
        if evidence.get("active") is True
        and environment.get("AGENTIC_PROCESS_MODE") != "dispatch-merges"
        else None
    )
    worker_attestation_verifier = (
        build_worker_attestation_verifier(environment, policy, worker_attestation_key)
        if evidence.get("active") is True
        and policy is not None
        and worker_attestation_key is not None
        else None
    )
    credential_authority = PostgresCredentialAuthority(store, context.project_id)
    backend = PostgresSnapshotBackend(
        store,
        context.project_id,
        GovernanceBackendFactory(
            catalog,
            selection_secret,
            high_risk_patterns=high_risk_patterns,
            assignment_credential_issuer=assignment_credential_issuer(signing_key, catalog, context=context),
            git_host_gateway=git_host_gateway,
            monitor_signal_gateway=git_host_gateway,
            worker_attestation_verifier=worker_attestation_verifier,
            active_binding_signing_key=signing_key,
            watcher_credential_current=credential_authority.actor_is_current,
            canonical_remote=str(registration["canonical_remote"]),
            context=context,
        ),
        credential_authority=credential_authority,
        indexed_sessions=True,
        merge_recovery=merge_recovery,
        policy_evidence_resolver=resolve_policy_evidence,
    )
    verifier = CredentialVerifier(
        signing_key,
        is_current=credential_authority.is_current,
    )
    app = create_app(
        backend,
        verifier,
        organization_id=context.organization_id,
        project_id=context.project_id,
        policy_binding={field: evidence[field] for field in POLICY_BINDING_FIELDS},
        policy_evidence_resolver=resolve_policy_evidence,
    )
    result = HealthcheckApp(app, store)
    if environment.get("AGENTIC_PROCESS_MODE") == "dispatch-comments":
        from agentic_task.pilot_publication import build_dispatcher

        result.publication_dispatcher = build_dispatcher(environment, store, backend, resolve_policy_evidence)
    if environment.get("AGENTIC_PROCESS_MODE") == "dispatch-merges":
        from agentic_task.pilot_merge_recovery import build_dispatcher

        result.merge_recovery_dispatcher = build_dispatcher(
            environment, store, backend, resolve_policy_evidence
        )
    return result


def migrate_database(environment: Mapping[str, str] = os.environ) -> None:
    """Apply schema changes and seed only the disabled repository binding."""

    if environment.get("AGENTIC_DB_USER") != "agentic_migrator":
        raise ConfigurationError("migration mode requires the migration-owner database role")
    store = PostgresStore(database_dsn(environment))
    runtime_password = _read_secret(
        environment, "AGENTIC_RUNTIME_DB_PASSWORD_FILE", minimum_bytes=32
    )
    try:
        decoded_runtime_password = runtime_password.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigurationError(
            "AGENTIC_RUNTIME_DB_PASSWORD_FILE must contain UTF-8 text"
        ) from exc
    from psycopg import sql

    with store.transaction() as cursor:
        cursor.execute(
            "SELECT rolname,rolsuper,rolcreaterole,rolcreatedb,rolreplication,"
            "rolbypassrls,rolcanlogin,rolinherit FROM pg_roles "
            "WHERE rolname='agentic_runtime'"
        )
        role = cursor.fetchone()
        expected = (
            "agentic_runtime",
            False,
            False,
            False,
            False,
            False,
            True,
            False,
        )
        if role is None:
            cursor.execute(
                sql.SQL(
                    "CREATE ROLE agentic_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    "NOREPLICATION NOINHERIT PASSWORD {}"
                ).format(sql.Literal(decoded_runtime_password)).as_string(cursor)
            )
        elif tuple(role[:6]) != expected[:6] or role[7] is not False:
            raise ConfigurationError("existing runtime database role is not restricted exactly")
        else:
            cursor.execute(
                sql.SQL("ALTER ROLE agentic_runtime LOGIN NOINHERIT PASSWORD {}")
                .format(sql.Literal(decoded_runtime_password)).as_string(cursor)
            )
    store.apply_migrations(_required_path(environment, "AGENTIC_MIGRATION_DIR"))
    require_runtime_database_privileges(store)
    template = load_registration(_required_path(environment, "AGENTIC_REGISTRATION_FILE"))
    ensure_disabled_registration(store, template)
    if environment.get("AGENTIC_COMMENT_PUBLICATION_FILE"):
        from agentic_task.publication import PublicationConfig, provision_publication

        config = PublicationConfig(**_load_json_object(
            _required_path(environment, "AGENTIC_COMMENT_PUBLICATION_FILE"), "comment publication",
        ))
        registered = store.registered_repository(EXPECTED_PROJECT_ID)
        assert registered is not None
        configured_remote, _, _ = pilot_remote_identity(
            f"https://github.com/{config.owner}/{config.repository}.git"
        )
        registered_remote, _, _ = pilot_remote_identity(registered["canonical_remote"])
        if (config.project_id != EXPECTED_PROJECT_ID or config.service_identity != EXPECTED_SERVICE_IDENTITY
                or configured_remote != registered_remote
                or str(config.repository_id) != EXPECTED_GIT_HOST_REPOSITORY_ID
                or config.target_branch != EXPECTED_TARGET_BRANCH):
            raise ConfigurationError("comment publication differs from registered pilot")
        provision_publication(store, config)
    if environment.get("AGENTIC_MERGE_RECOVERY_FILE"):
        from agentic_task.merge_recovery import (
            MergeRecoveryConfig,
            provision_merge_recovery,
        )

        config = MergeRecoveryConfig(
            **_load_json_object(
                _required_path(environment, "AGENTIC_MERGE_RECOVERY_FILE"),
                "merge recovery",
            )
        )
        registered = store.registered_repository(EXPECTED_PROJECT_ID)
        assert registered is not None
        configured_remote, _, _ = pilot_remote_identity(
            f"https://github.com/{config.owner}/{config.repository}.git"
        )
        registered_remote, _, _ = pilot_remote_identity(registered["canonical_remote"])
        if (
            config.project_id != EXPECTED_PROJECT_ID
            or config.service_identity != EXPECTED_SERVICE_IDENTITY
            or configured_remote != registered_remote
            or str(config.repository_id) != EXPECTED_GIT_HOST_REPOSITORY_ID
            or config.target_branch != EXPECTED_TARGET_BRANCH
        ):
            raise ConfigurationError("merge recovery differs from registered pilot")
        provision_merge_recovery(store, config)


def require_runtime_database_privileges(store: PostgresStore) -> None:
    expected_table_grants = {
        (table, "SELECT")
        for table in (
            "repositories",
            "repository_clones",
            "agent_principals",
            "credentials",
            "worker_registrations",
            "human_principals",
            "devices",
            "sessions",
            "audit_events",
            "coordination_snapshots",
            "publication_projects",
            "merge_recovery_projects",
        )
    } | {("coordination_snapshots", "INSERT")} | {
        (table, privilege)
        for table in (
            "coordination_heads",
            "coordination_records",
            "external_effect_attempts",
            "publication_jobs",
            "merge_effect_attempts",
        )
        for privilege in ("SELECT", "INSERT", "UPDATE")
    } | {
        (table, privilege)
        for table in (
            "coordination_replay",
            "coordination_audit",
            "external_effect_deliveries",
            "publication_exclusions",
            "merge_effect_subjects",
        )
        for privilege in ("SELECT", "INSERT")
    }
    with store.transaction() as cursor:
        cursor.execute(
            "SELECT table_name,privilege_type FROM information_schema.role_table_grants "
            "WHERE grantee='agentic_runtime' AND table_schema='public'"
        )
        table_grants = {tuple(row) for row in cursor.fetchall()}
        cursor.execute(
            "SELECT has_database_privilege('agentic_runtime',current_database(),'CONNECT'),"
            "has_schema_privilege('agentic_runtime','public','USAGE'),"
            "has_schema_privilege('agentic_runtime','public','CREATE'),"
            "has_sequence_privilege('agentic_runtime',"
            "'coordination_snapshots_sequence_seq','USAGE'),"
            "has_sequence_privilege('agentic_runtime',"
            "'coordination_snapshots_sequence_seq','SELECT'),"
            "has_table_privilege('agentic_runtime','repositories','UPDATE'),"
            "(has_table_privilege('agentic_runtime','audit_events','INSERT') OR "
            "has_table_privilege('agentic_runtime','audit_events','UPDATE') OR "
            "has_table_privilege('agentic_runtime','audit_events','DELETE')),"
            "(has_table_privilege('agentic_runtime','coordination_snapshots','UPDATE') OR "
            "has_table_privilege('agentic_runtime','coordination_snapshots','DELETE')),"
            "(SELECT count(*)=0 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles "
            "WHERE rolname='agentic_runtime'))"
        )
        privilege_flags = cursor.fetchone()
    if table_grants != expected_table_grants or privilege_flags != (
        True,
        True,
        False,
        True,
        True,
        False,
        False,
        False,
        True,
    ):
        raise ConfigurationError("runtime database privileges are not restricted exactly")


def main() -> int:
    try:
        process_mode = os.environ.get("AGENTIC_PROCESS_MODE", "service")
        if process_mode == "migrate":
            migrate_database(os.environ)
            return 0
        if process_mode == "dispatch-comments":
            from agentic_task.pilot_publication import run

            return run(build_application(os.environ).publication_dispatcher)
        if process_mode == "dispatch-merges":
            from agentic_task.pilot_merge_recovery import run

            return run(build_application(os.environ).merge_recovery_dispatcher)
        if process_mode != "service":
            raise ConfigurationError(
                "AGENTIC_PROCESS_MODE must be service, migrate, dispatch-comments or dispatch-merges"
            )
        host, port, log_level = _listen_configuration(os.environ)
        app = build_application(os.environ)
        import uvicorn

        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level=log_level,
            access_log=False,
            proxy_headers=False,
            server_header=False,
            workers=1,
        )
        return 0
    except ConfigurationError as exc:
        print(f"pilot service configuration error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        # Database drivers can include DSNs in exception messages, so only the
        # exception type is safe at this boundary.
        print(f"pilot service startup failed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
