"""Provision the exact example-consumer pilot identity domain in PostgreSQL.

The command is deliberately repository-specific. It creates or verifies the
disabled repository registration, humans, devices, clones, agent principals,
base polling credentials, sessions, and worker registrations described by one
audited manifest. Raw bearer credentials are written only to private files
outside the repository and are never printed or stored in PostgreSQL.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from itertools import product
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any
from urllib.parse import quote

from agentic_task.deployment_profile import (DeploymentProfile, DeploymentProfileError,
    PILOT_BOOTSTRAP, pilot_context, require_pilot, lock_repository_registration)
from agentic_task import pilot_service
from agentic_task.auth import CredentialIssuer
from agentic_task.postgres import PostgresStore, lock_project
from agentic_task.vendor_identity import require_canonical_vendor


INSTALL_ROOT = Path(__file__).resolve().parents[1]
ORGANIZATION_ID = PILOT_BOOTSTRAP.organization_id
PROJECT_ID = PILOT_BOOTSTRAP.project_id
GIT_HOST_REPOSITORY_ID = PILOT_BOOTSTRAP.git_host_repository_id
SERVICE_IDENTITY = PILOT_BOOTSTRAP.service_identity
TARGET_BRANCH = PILOT_BOOTSTRAP.target_branch
CANONICAL_ROLES = frozenset(
    {
        "proposer",
        "correctness",
        "security",
        "adjudicator",
        "integration",
        "monitor",
        "rollback",
    }
)
WORKER_ROLES = CANONICAL_ROLES - {"proposer"}
PRIVATE_OUTPUT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")
OPERATOR_AUTHORIZATION_TTL_SECONDS = 300
_GITHUB_OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
OPERATOR_AUTHORIZATION_FIELDS = frozenset(
    {
        "schema_version",
        "project_id",
        "operation",
        "manifest_sha256",
        "human_principal_id",
        "device_id",
        "issued_at",
        "expires_at",
        "nonce",
        "signature",
    }
)


class ProvisioningError(RuntimeError):
    """Fail-closed provisioning error whose message contains no secret."""


@dataclass(frozen=True)
class OperatorAuthorization:
    project_id: str
    manifest_identity: tuple[str, ...]
    operation: str
    manifest_hash: str
    human_principal_id: str
    device_id: str
    issued_at: int
    expires_at: int
    nonce: str
    authorization_hash: str
    ed25519_public_key: str
    public_key_fingerprint: str


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _canonical_hash(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def pilot_remote_identity(remote: object) -> tuple[str, str, str]:
    try:
        profile = pilot_context(remote)
        return profile.canonical_remote, profile.github_owner, profile.github_repository
    except DeploymentProfileError as exc:
        raise ProvisioningError(str(exc)) from exc


def _manifest_context(manifest: Mapping[str, Any], context: DeploymentProfile | None = None) -> DeploymentProfile:
    try:
        if context is None:
            context = pilot_context(manifest.get("repository", {}).get("canonical_remote"))
        context.require_manifest(manifest)
        return context
    except (DeploymentProfileError, AttributeError) as exc:
        raise ProvisioningError(str(exc)) from exc


def _require_active_context(context: DeploymentProfile) -> None:
    try:
        require_pilot(context)
    except DeploymentProfileError as exc:
        raise ProvisioningError(str(exc)) from exc


def _require_authorization_context(authorization: OperatorAuthorization, context: DeploymentProfile,
                                   operation: str, manifest_hash: str) -> None:
    if (authorization.project_id != context.project_id
            or authorization.manifest_identity != context.identity
            or authorization.operation != operation or authorization.manifest_hash != manifest_hash):
        raise ProvisioningError("operator authorization does not match selected context, manifest or operation")


def load_operator_authorization(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProvisioningError("operator authorization is unavailable or invalid JSON") from exc
    if not isinstance(value, dict) or set(value) != OPERATOR_AUTHORIZATION_FIELDS:
        raise ProvisioningError("operator authorization has unexpected fields")
    return value


def verify_operator_authorization(
    artifact: Mapping[str, Any],
    manifest: Mapping[str, Any],
    *,
    operation: str,
    now_epoch: int,
    context: DeploymentProfile | None = None,
) -> OperatorAuthorization:
    """Verify one offline Ed25519 authorization against the manifest admin device."""

    if operation not in {
        "pilot.identity.provision",
        "pilot.policy.activate",
        "pilot.credentials.rotate",
        "pilot.repository.rebind",
    }:
        raise ProvisioningError("operator authorization operation is invalid")
    context = _manifest_context(manifest, context)
    if operation != "pilot.identity.provision":
        _require_active_context(context)
    manifest_hash = _canonical_hash(manifest)
    issued_at = artifact.get("issued_at")
    expires_at = artifact.get("expires_at")
    nonce = artifact.get("nonce")
    human_id = artifact.get("human_principal_id")
    device_id = artifact.get("device_id")
    signature_text = artifact.get("signature")
    if (
        set(artifact) != OPERATOR_AUTHORIZATION_FIELDS
        or artifact.get("schema_version") != "1.0"
        or artifact.get("project_id") != context.project_id
        or artifact.get("operation") != operation
        or artifact.get("manifest_sha256") != manifest_hash
        or isinstance(issued_at, bool)
        or not isinstance(issued_at, int)
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, int)
        or issued_at > now_epoch
        or expires_at <= now_epoch
        or not 0 < expires_at - issued_at <= OPERATOR_AUTHORIZATION_TTL_SECONDS
        or not isinstance(nonce, str)
        or re.fullmatch(r"[A-Za-z0-9_-]{22,128}", nonce) is None
        or not isinstance(human_id, str)
        or not isinstance(device_id, str)
        or not isinstance(signature_text, str)
        or not signature_text.startswith("ed25519:")
    ):
        raise ProvisioningError("operator authorization binding or lifetime is invalid")
    human = next(
        (item for item in manifest["humans"] if item["human_principal_id"] == human_id),
        None,
    )
    device = next(
        (item for item in manifest["devices"] if item["device_id"] == device_id),
        None,
    )
    if (
        human is None
        or human.get("constitutional_admin") is not True
        or device is None
        or device.get("human_principal_id") != human_id
    ):
        raise ProvisioningError("operator is not a constitutional administrator device")
    public_key_text = device.get("ed25519_public_key")
    fingerprint = device.get("public_key_fingerprint")
    if (
        not isinstance(public_key_text, str)
        or not public_key_text.startswith("ed25519:")
        or not isinstance(fingerprint, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", fingerprint) is None
    ):
        raise ProvisioningError("operator device has no valid Ed25519 key binding")
    try:
        public_key_bytes = base64.b64decode(public_key_text.removeprefix("ed25519:"), validate=True)
        signature = base64.b64decode(signature_text.removeprefix("ed25519:"), validate=True)
    except ValueError as exc:
        raise ProvisioningError("operator authorization key material is invalid") from exc
    if (
        len(public_key_bytes) != 32
        or len(signature) != 64
        or fingerprint != "sha256:" + hashlib.sha256(public_key_bytes).hexdigest()
    ):
        raise ProvisioningError("operator authorization key fingerprint is invalid")
    payload = {name: value for name, value in artifact.items() if name != "signature"}
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        Ed25519PublicKey.from_public_bytes(public_key_bytes).verify(
            signature,
            b"multi-agentic-operator-authorization-v1\0" + _canonical_bytes(payload),
        )
    except (InvalidSignature, ValueError) as exc:
        raise ProvisioningError("operator authorization signature is invalid") from exc
    return OperatorAuthorization(
        project_id=context.project_id,
        manifest_identity=context.identity,
        operation=operation,
        manifest_hash=manifest_hash,
        human_principal_id=human_id,
        device_id=device_id,
        issued_at=issued_at,
        expires_at=expires_at,
        nonce=nonce,
        authorization_hash=_canonical_hash(artifact),
        ed25519_public_key=public_key_text,
        public_key_fingerprint=fingerprint,
    )


def _string(record: Mapping[str, Any], key: str, label: str) -> str:
    value = record.get(key)
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 256
        or any(ord(character) < 0x21 or ord(character) > 0x7E for character in value)
    ):
        raise ProvisioningError(f"{label} {key} is invalid")
    return value


def _text(record: Mapping[str, Any], key: str, label: str) -> str:
    value = record.get(key)
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 256
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
    ):
        raise ProvisioningError(f"{label} {key} is invalid")
    return value


def _records(value: object, label: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ProvisioningError(f"{label} must be a list of objects")
    return value


def _roles(value: object, *, worker: bool, label: str) -> list[str]:
    allowed = WORKER_ROLES if worker else CANONICAL_ROLES
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(role, str) and role in allowed for role in value)
        or value != sorted(set(value))
    ):
        raise ProvisioningError(f"{label} roles are invalid")
    return value


def _independent_manifest_identities(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    left_lineage = set(left["delegation_lineage"])
    right_lineage = set(right["delegation_lineage"])
    return not any(
        (
            left["agent_principal_id"] == right["agent_principal_id"],
            left["delegation_root_id"] == right["delegation_root_id"],
            left["agent_principal_id"] in right_lineage,
            right["agent_principal_id"] in left_lineage,
            left["session_id"] == right["session_id"],
            left["credential_id"] == right["credential_id"],
        )
    )


def _require_satisfiable_topology(principals: Sequence[Mapping[str, Any]]) -> None:
    proposers = [principal for principal in principals if "proposer" in principal["roles"]]
    workers = [
        principal
        for principal in principals
        if principal["worker_roles"]
        and principal["available"] is True
        and principal["model_family_verified"] is True
        and all(_independent_manifest_identities(principal, proposer) for proposer in proposers)
    ]
    if any(
        not any(
            "correctness" in worker["worker_roles"]
            and worker["vendor"] != proposer["vendor"]
            for worker in workers
        )
        for proposer in proposers
    ):
        raise ProvisioningError(
            "pilot worker topology lacks a different-vendor reviewer for a proposer"
        )
    ordered_roles = (
        "correctness",
        "security",
        "adjudicator",
        "integration",
        "monitor",
        "rollback",
    )
    candidate_sets = [
        [principal for principal in workers if role in principal["worker_roles"]]
        for role in ordered_roles
    ]
    if any(not candidates for candidates in candidate_sets):
        raise ProvisioningError("pilot worker topology lacks a constitutional role")
    for combination in product(*candidate_sets):
        if combination[0]["model_family"] == combination[1]["model_family"]:
            continue
        if all(
            _independent_manifest_identities(left, right)
            for index, left in enumerate(combination)
            for right in combination[index + 1 :]
        ):
            return
    raise ProvisioningError(
        "pilot worker topology cannot satisfy independent review, adjudication, "
        "integration, monitor, and rollback assignments"
    )


def load_manifest(path: Path, *, context: DeploymentProfile | None = None) -> dict[str, Any]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProvisioningError("provisioning manifest is unavailable or invalid JSON") from exc
    if not isinstance(manifest, dict) or set(manifest) != {
        "schema_version",
        "organization",
        "repository",
        "humans",
        "devices",
        "clones",
        "principals",
    }:
        raise ProvisioningError("provisioning manifest has unexpected fields")
    if manifest.get("schema_version") != "1.0":
        raise ProvisioningError("provisioning manifest schema version is unsupported")
    organization = manifest.get("organization")
    repository = manifest.get("repository")
    if not isinstance(organization, dict) or set(organization) != {"id", "name"}:
        raise ProvisioningError("provisioning organization is invalid")
    if not isinstance(repository, dict) or set(repository) != {
        "project_id",
        "canonical_remote",
        "git_host_repository_id",
        "service_identity",
        "target_branch",
    }:
        raise ProvisioningError("provisioning repository is invalid")
    context = _manifest_context(manifest, context)
    _text(organization, "name", "organization")

    humans = _records(manifest["humans"], "humans")
    devices = _records(manifest["devices"], "devices")
    clones = _records(manifest["clones"], "clones")
    principals = _records(manifest["principals"], "principals")
    if not humans or not devices or not clones or not principals:
        raise ProvisioningError("pilot provisioning sets must all be non-empty")
    if not any(human.get("constitutional_admin") is True for human in humans):
        raise ProvisioningError("pilot provisioning requires a constitutional administrator")

    human_ids: set[str] = set()
    for index, human in enumerate(humans):
        label = f"human {index}"
        if set(human) != {
            "human_principal_id",
            "external_subject",
            "display_name",
            "constitutional_admin",
        }:
            raise ProvisioningError(f"{label} has unexpected fields")
        human_id = _string(human, "human_principal_id", label)
        _string(human, "external_subject", label)
        _text(human, "display_name", label)
        if human_id in human_ids or not isinstance(human["constitutional_admin"], bool):
            raise ProvisioningError(f"{label} is duplicated or invalid")
        human_ids.add(human_id)

    device_ids: set[str] = set()
    device_humans: dict[str, str] = {}
    for index, device in enumerate(devices):
        label = f"device {index}"
        if set(device) != {
            "device_id",
            "human_principal_id",
            "ed25519_public_key",
            "public_key_fingerprint",
            "label",
        }:
            raise ProvisioningError(f"{label} has unexpected fields")
        device_id = _string(device, "device_id", label)
        human_id = _string(device, "human_principal_id", label)
        _string(device, "ed25519_public_key", label)
        _string(device, "public_key_fingerprint", label)
        _text(device, "label", label)
        if device_id in device_ids or human_id not in human_ids:
            raise ProvisioningError(f"{label} is duplicated or references another pilot")
        device_ids.add(device_id)
        device_humans[device_id] = human_id

    clone_ids: set[str] = set()
    clone_devices: dict[str, str] = {}
    for index, clone in enumerate(clones):
        label = f"clone {index}"
        if set(clone) != {
            "clone_id",
            "worktree_id",
            "device_id",
            "workspace_fingerprint",
        }:
            raise ProvisioningError(f"{label} has unexpected fields")
        clone_id = _string(clone, "clone_id", label)
        _string(clone, "worktree_id", label)
        device_id = _string(clone, "device_id", label)
        _string(clone, "workspace_fingerprint", label)
        if clone_id in clone_ids or device_id not in device_ids:
            raise ProvisioningError(f"{label} is duplicated or references another pilot")
        clone_ids.add(clone_id)
        clone_devices[clone_id] = device_id

    principal_ids: set[str] = set()
    principal_lineages: dict[str, list[str]] = {}
    principal_roots: dict[str, str] = {}
    credential_ids: set[str] = set()
    session_ids: set[str] = set()
    worker_ids: set[str] = set()
    worker_delegation_roots: set[str] = set()
    observed_worker_roles: set[str] = set()
    verified_worker_families: set[str] = set()
    proposer_present = False
    for index, principal in enumerate(principals):
        label = f"principal {index}"
        if set(principal) != {
            "human_principal_id",
            "agent_principal_id",
            "delegation_root_id",
            "delegation_lineage",
            "parent_agent_principal_id",
            "device_id",
            "clone_id",
            "runtime",
            "model",
            "model_family",
            "vendor",
            "model_family_verified",
            "session_id",
            "credential_id",
            "roles",
            "worker_id",
            "worker_roles",
            "available",
        }:
            raise ProvisioningError(f"{label} has unexpected fields")
        principal_id = _string(principal, "agent_principal_id", label)
        human_id = _string(principal, "human_principal_id", label)
        device_id = _string(principal, "device_id", label)
        clone_id = _string(principal, "clone_id", label)
        credential_id = _string(principal, "credential_id", label)
        session_id = _string(principal, "session_id", label)
        delegation_root_id = _string(principal, "delegation_root_id", label)
        for field in ("runtime", "model", "model_family", "vendor"):
            _string(principal, field, label)
        try:
            require_canonical_vendor(
                principal["runtime"], principal["model_family"], principal["vendor"]
            )
        except ValueError as exc:
            raise ProvisioningError(f"{label} vendor provenance is invalid") from exc
        lineage = principal["delegation_lineage"]
        if not isinstance(lineage, list) or not all(
            isinstance(value, str) and value and value == value.strip() for value in lineage
        ):
            raise ProvisioningError(f"{label} delegation lineage is invalid")
        parent = principal["parent_agent_principal_id"]
        if parent is not None and (not isinstance(parent, str) or parent not in principal_ids):
            raise ProvisioningError(f"{label} parent must precede its child")
        expected_lineage = [] if parent is None else [*principal_lineages[parent], parent]
        if lineage != expected_lineage or (
            parent is not None and delegation_root_id != principal_roots[parent]
        ):
            raise ProvisioningError(f"{label} delegation lineage or root is inconsistent")
        roles = _roles(principal["roles"], worker=False, label=label)
        proposer_present = proposer_present or "proposer" in roles
        worker_roles_raw = principal["worker_roles"]
        if worker_roles_raw:
            worker_roles = _roles(worker_roles_raw, worker=True, label=label)
        elif worker_roles_raw == []:
            worker_roles = []
        else:
            raise ProvisioningError(f"{label} worker roles are invalid")
        worker_id = principal["worker_id"]
        if worker_roles:
            if not isinstance(worker_id, str) or not worker_id or worker_id in worker_ids:
                raise ProvisioningError(f"{label} worker ID is missing or duplicated")
            if not set(worker_roles) <= set(roles):
                raise ProvisioningError(f"{label} worker roles exceed credential roles")
            delegation_root = principal["delegation_root_id"]
            if delegation_root in worker_delegation_roots:
                raise ProvisioningError(f"{label} duplicates a worker delegation root")
            worker_delegation_roots.add(delegation_root)
            observed_worker_roles.update(worker_roles)
            if principal["model_family_verified"] is True:
                verified_worker_families.add(principal["model_family"])
            worker_ids.add(worker_id)
        elif worker_id is not None:
            raise ProvisioningError(f"{label} worker ID requires worker roles")
        if (
            principal_id in principal_ids
            or credential_id in credential_ids
            or session_id in session_ids
            or human_id not in human_ids
            or device_id not in device_ids
            or device_humans[device_id] != human_id
            or clone_id not in clone_ids
            or clone_devices.get(clone_id) != device_id
            or not isinstance(principal["model_family_verified"], bool)
            or not isinstance(principal["available"], bool)
        ):
            raise ProvisioningError(f"{label} identity binding is invalid")
        principal_ids.add(principal_id)
        principal_lineages[principal_id] = list(lineage)
        principal_roots[principal_id] = delegation_root_id
        credential_ids.add(credential_id)
        session_ids.add(session_id)
    if not proposer_present:
        raise ProvisioningError("pilot provisioning requires a proposer principal")
    if observed_worker_roles != WORKER_ROLES:
        raise ProvisioningError("pilot provisioning must cover every constitutional worker role")
    if len(verified_worker_families) < 2:
        raise ProvisioningError("pilot provisioning requires two verified worker model families")
    _require_satisfiable_topology(principals)
    return manifest


def _require_materialized_manifest(manifest: Mapping[str, Any]) -> None:
    def reject_placeholder(value: object) -> None:
        if isinstance(value, str) and value.startswith("replace-"):
            raise ProvisioningError("provisioning manifest still contains placeholders")
        if isinstance(value, Mapping):
            for nested in value.values():
                reject_placeholder(nested)
        elif isinstance(value, list):
            for nested in value:
                reject_placeholder(nested)

    reject_placeholder(manifest)
    for device in manifest["devices"]:
        public_key_text = device["ed25519_public_key"]
        fingerprint = device["public_key_fingerprint"]
        try:
            public_key = base64.b64decode(public_key_text.removeprefix("ed25519:"), validate=True)
        except (AttributeError, ValueError) as exc:
            raise ProvisioningError("device Ed25519 public key is invalid") from exc
        if (
            not public_key_text.startswith("ed25519:")
            or len(public_key) != 32
            or fingerprint != "sha256:" + hashlib.sha256(public_key).hexdigest()
        ):
            raise ProvisioningError("device Ed25519 key fingerprint is invalid")


def _fetchone(cursor: Any, query: str, params: tuple[Any, ...]) -> tuple[Any, ...] | None:
    cursor.execute(query, params)
    return cursor.fetchone()


def _consume_operator_authorization(
    cursor: Any,
    authorization: OperatorAuthorization,
    *, context: DeploymentProfile, operation: str, manifest_hash: str,
) -> None:
    _require_active_context(context)
    _require_authorization_context(authorization, context, operation, manifest_hash)
    cursor.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"operator-authorization:{context.project_id}",),
    )
    actor = _fetchone(
        cursor,
        "SELECT m.constitutional_admin,h.disabled_at,d.human_principal_id,"
        "d.ed25519_public_key,d.public_key_fingerprint,d.revoked_at "
        "FROM memberships m JOIN human_principals h ON h.id=m.human_principal_id "
        "JOIN devices d ON d.human_principal_id=h.id WHERE m.organization_id=%s "
        "AND h.id=%s AND d.id=%s",
        (
            context.organization_id,
            authorization.human_principal_id,
            authorization.device_id,
        ),
    )
    if actor != (
        True,
        None,
        authorization.human_principal_id,
        authorization.ed25519_public_key,
        authorization.public_key_fingerprint,
        None,
    ):
        raise ProvisioningError("operator authorization no longer names an active admin device")
    replay = _fetchone(
        cursor,
        "SELECT authorization_hash FROM operator_authorizations "
        "WHERE authorization_hash=%s OR nonce=%s",
        (authorization.authorization_hash, authorization.nonce),
    )
    if replay is not None:
        raise ProvisioningError("operator authorization was already consumed")
    cursor.execute(
        "INSERT INTO operator_authorizations(authorization_hash,nonce,organization_id,"
        "project_id,human_principal_id,device_id,operation,manifest_hash,issued_at,expires_at) "
        "SELECT %s,%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s),to_timestamp(%s) "
        "WHERE clock_timestamp() >= to_timestamp(%s) "
        "AND clock_timestamp() < to_timestamp(%s) RETURNING authorization_hash",
        (
            authorization.authorization_hash,
            authorization.nonce,
            context.organization_id,
            context.project_id,
            authorization.human_principal_id,
            authorization.device_id,
            authorization.operation,
            authorization.manifest_hash,
            authorization.issued_at,
            authorization.expires_at,
            authorization.issued_at,
            authorization.expires_at,
        ),
    )
    inserted = cursor.fetchone()
    if inserted != (authorization.authorization_hash,):
        raise ProvisioningError("operator authorization expired before it was consumed")


def _insert_then_require(
    cursor: Any,
    *,
    insert_sql: str,
    insert_params: tuple[Any, ...],
    select_sql: str,
    select_params: tuple[Any, ...],
    expected: tuple[Any, ...],
    label: str,
) -> None:
    cursor.execute(insert_sql, insert_params)
    observed = _fetchone(cursor, select_sql, select_params)
    if observed != expected:
        raise ProvisioningError(f"existing {label} conflicts with the audited manifest")


def _scope_record(
    principal: Mapping[str, Any], *, session_id: str | None = None, context: DeploymentProfile = PILOT_BOOTSTRAP
) -> dict[str, Any]:
    return {
        "organization_id": context.organization_id,
        "project_id": context.project_id,
        "human_principal_id": principal["human_principal_id"],
        "agent_principal_id": principal["agent_principal_id"],
        "delegation_root_id": principal["delegation_root_id"],
        "session_id": principal["session_id"] if session_id is None else session_id,
        "credential_id": principal["credential_id"],
        "roles": principal["roles"],
    }


def _build_catalog(manifest: Mapping[str, Any], *, context: DeploymentProfile | None = None) -> dict[str, Any]:
    """Build the stable catalog whose clone remote is part of the audit hash."""

    context = _manifest_context(manifest, context)
    canonical_remote = context.canonical_remote
    return {
        "schema_version": "1.0",
        "project_id": context.project_id,
        "clones": [
            {
                "clone_id": clone["clone_id"],
                "worktree_id": clone["worktree_id"],
                "device_id": clone["device_id"],
                "canonical_remote": canonical_remote,
            }
            for clone in manifest["clones"]
        ],
        "principals": [
            {
                "human_principal_id": principal["human_principal_id"],
                "agent_principal_id": principal["agent_principal_id"],
                "delegation_root_id": principal["delegation_root_id"],
                "delegation_lineage": principal["delegation_lineage"],
                "device_id": principal["device_id"],
                "clone_id": principal["clone_id"],
                "runtime": principal["runtime"],
                "model": principal["model"],
                "model_family": principal["model_family"],
                "vendor": principal["vendor"],
                "roles": principal["roles"],
                "worker_id": principal["worker_id"],
                "worker_roles": principal["worker_roles"],
                "model_family_verified": principal["model_family_verified"],
                "available": principal["available"],
            }
            for principal in manifest["principals"]
        ],
    }


def provision(
    store: PostgresStore,
    manifest: Mapping[str, Any],
    signing_key: bytes,
    authorization: OperatorAuthorization,
    *,
    context: DeploymentProfile | None = None,
    ttl_seconds: int,
    now_epoch: int,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Apply or verify one exact manifest and return catalog plus raw tokens."""

    context = _manifest_context(manifest, context)
    _require_active_context(context)
    _require_authorization_context(authorization, context, "pilot.identity.provision", _canonical_hash(manifest))
    _require_materialized_manifest(manifest)
    if len(signing_key) < 32:
        raise ProvisioningError("service signing key contains invalid material")
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or ttl_seconds <= 0
        or ttl_seconds > 3600
    ):
        raise ProvisioningError("credential TTL must be between 1 and 3600 seconds")
    if isinstance(now_epoch, bool) or not isinstance(now_epoch, int) or now_epoch < 0:
        raise ProvisioningError("provisioning clock is invalid")
    manifest_hash = _canonical_hash(manifest)
    if (
        authorization.operation != "pilot.identity.provision"
        or authorization.manifest_hash != manifest_hash
    ):
        raise ProvisioningError("operator authorization does not permit provisioning")
    tokens: dict[str, str] = {}
    canonical_remote = pilot_remote_identity(manifest["repository"]["canonical_remote"])[0]
    catalog = _build_catalog(manifest, context=context)

    with store.transaction() as cursor:
        try:
            lock_repository_registration(cursor, context)
        except DeploymentProfileError as exc:
            raise ProvisioningError(str(exc)) from exc
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"provision:{context.project_id}",))
        organization = manifest["organization"]
        _insert_then_require(
            cursor,
            insert_sql="INSERT INTO organizations(id,name) VALUES (%s,%s) ON CONFLICT DO NOTHING",
            insert_params=(context.organization_id, organization["name"]),
            select_sql="SELECT id,name FROM organizations WHERE id=%s",
            select_params=(context.organization_id,),
            expected=(context.organization_id, organization["name"]),
            label="organization",
        )
        cursor.execute(
            "INSERT INTO repositories(project_id,organization_id,canonical_remote,"
            "git_host_repository_id,service_identity,target_branch,enabled) "
            "VALUES (%s,%s,%s,%s,%s,%s,false) ON CONFLICT DO NOTHING",
            (
                context.project_id,
                context.organization_id,
                canonical_remote,
                context.git_host_repository_id,
                context.service_identity,
                context.target_branch,
            ),
        )
        observed_repository = _fetchone(
            cursor,
            "SELECT organization_id,canonical_remote,git_host_repository_id,service_identity,"
            "target_branch FROM repositories WHERE project_id=%s",
            (context.project_id,),
        )
        if observed_repository is None or (
            observed_repository[0] != context.organization_id
            or observed_repository[1] != canonical_remote
            or tuple(observed_repository[2:])
            != (context.git_host_repository_id, context.service_identity, context.target_branch)
        ):
            raise ProvisioningError("existing repository conflicts with the example-consumer pilot")

        for human in manifest["humans"]:
            human_id = human["human_principal_id"]
            _insert_then_require(
                cursor,
                insert_sql="INSERT INTO human_principals(id,organization_id,external_subject,"
                "display_name) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                insert_params=(
                    human_id,
                    context.organization_id,
                    human["external_subject"],
                    human["display_name"],
                ),
                select_sql="SELECT organization_id,external_subject,display_name,disabled_at "
                "FROM human_principals WHERE id=%s",
                select_params=(human_id,),
                expected=(context.organization_id, human["external_subject"], human["display_name"], None),
                label=f"human {human_id}",
            )
            _insert_then_require(
                cursor,
                insert_sql="INSERT INTO memberships(organization_id,human_principal_id,"
                "constitutional_admin) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                insert_params=(context.organization_id, human_id, human["constitutional_admin"]),
                select_sql="SELECT organization_id,human_principal_id,constitutional_admin "
                "FROM memberships WHERE organization_id=%s AND human_principal_id=%s",
                select_params=(context.organization_id, human_id),
                expected=(context.organization_id, human_id, human["constitutional_admin"]),
                label=f"membership {human_id}",
            )

        for device in manifest["devices"]:
            _insert_then_require(
                cursor,
                insert_sql="INSERT INTO devices(id,human_principal_id,ed25519_public_key,"
                "public_key_fingerprint,label) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                insert_params=(
                    device["device_id"],
                    device["human_principal_id"],
                    device["ed25519_public_key"],
                    device["public_key_fingerprint"],
                    device["label"],
                ),
                select_sql="SELECT human_principal_id,ed25519_public_key,public_key_fingerprint,"
                "label,revoked_at FROM devices WHERE id=%s",
                select_params=(device["device_id"],),
                expected=(
                    device["human_principal_id"],
                    device["ed25519_public_key"],
                    device["public_key_fingerprint"],
                    device["label"],
                    None,
                ),
                label=f"device {device['device_id']}",
            )

        _consume_operator_authorization(cursor, authorization, context=context, operation="pilot.identity.provision", manifest_hash=manifest_hash)

        for clone in manifest["clones"]:
            _insert_then_require(
                cursor,
                insert_sql="INSERT INTO repository_clones(id,project_id,device_id,worktree_id,"
                "workspace_fingerprint) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                insert_params=(
                    clone["clone_id"],
                    context.project_id,
                    clone["device_id"],
                    clone["worktree_id"],
                    clone["workspace_fingerprint"],
                ),
                select_sql="SELECT project_id,device_id,worktree_id,workspace_fingerprint "
                "FROM repository_clones WHERE id=%s",
                select_params=(clone["clone_id"],),
                expected=(
                    context.project_id,
                    clone["device_id"],
                    clone["worktree_id"],
                    clone["workspace_fingerprint"],
                ),
                label=f"clone {clone['clone_id']}",
            )

        for principal in manifest["principals"]:
            principal_id = principal["agent_principal_id"]
            _insert_then_require(
                cursor,
                insert_sql="INSERT INTO agent_principals(id,organization_id,human_principal_id,"
                "device_id,delegation_root_id,parent_agent_principal_id,registered_runtime,"
                "registered_model_family) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT DO NOTHING",
                insert_params=(
                    principal_id,
                    context.organization_id,
                    principal["human_principal_id"],
                    principal["device_id"],
                    principal["delegation_root_id"],
                    principal["parent_agent_principal_id"],
                    principal["runtime"],
                    principal["model_family"],
                ),
                select_sql="SELECT organization_id,human_principal_id,device_id,delegation_root_id,"
                "parent_agent_principal_id,registered_runtime,registered_model_family,enabled "
                "FROM agent_principals WHERE id=%s",
                select_params=(principal_id,),
                expected=(
                    context.organization_id,
                    principal["human_principal_id"],
                    principal["device_id"],
                    principal["delegation_root_id"],
                    principal["parent_agent_principal_id"],
                    principal["runtime"],
                    principal["model_family"],
                    True,
                ),
                label=f"agent principal {principal_id}",
            )
            scope = _scope_record(principal, context=context)
            scope_hash = _canonical_hash(scope)
            credential_id = principal["credential_id"]
            row = _fetchone(
                cursor,
                "SELECT agent_principal_id,human_principal_id,project_id,delegation_root_id,"
                "token_session_id,roles,scope_hash,extract(epoch from issued_at)::bigint,"
                "extract(epoch from expires_at)::bigint,revoked_at FROM credentials WHERE id=%s",
                (credential_id,),
            )
            if row is None:
                issued_at = now_epoch
                expires_at = now_epoch + ttl_seconds
                cursor.execute(
                    "INSERT INTO credentials(id,agent_principal_id,human_principal_id,project_id,"
                    "delegation_root_id,token_session_id,roles,scope_hash,issued_at,expires_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,to_timestamp(%s),to_timestamp(%s))",
                    (
                        credential_id,
                        principal_id,
                        principal["human_principal_id"],
                        context.project_id,
                        principal["delegation_root_id"],
                        principal["session_id"],
                        json.dumps(principal["roles"]),
                        scope_hash,
                        issued_at,
                        expires_at,
                    ),
                )
            else:
                observed_roles = row[5]
                if isinstance(observed_roles, str):
                    observed_roles = json.loads(observed_roles)
                expected_scope = (
                    principal_id,
                    principal["human_principal_id"],
                    context.project_id,
                    principal["delegation_root_id"],
                    principal["session_id"],
                    principal["roles"],
                    scope_hash,
                )
                if (
                    tuple((*row[:5], observed_roles, row[6])) != expected_scope
                    or row[9] is not None
                ):
                    raise ProvisioningError(
                        f"existing credential {credential_id} conflicts or is revoked"
                    )
                issued_at = int(row[7])
                expires_at = int(row[8])
                if expires_at <= now_epoch or not 0 < expires_at - issued_at <= 3600:
                    raise ProvisioningError(
                        f"existing credential {credential_id} is expired; rotate its manifest ID"
                    )
            token = CredentialIssuer(
                signing_key, clock=lambda issued_at=issued_at: float(issued_at)
            ).issue(**scope, ttl_seconds=expires_at - issued_at)
            tokens[credential_id] = token

            _insert_then_require(
                cursor,
                insert_sql="INSERT INTO sessions(id,project_id,clone_id,agent_principal_id,"
                "credential_id,runtime,model,roles) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb) "
                "ON CONFLICT DO NOTHING",
                insert_params=(
                    principal["session_id"],
                    context.project_id,
                    principal["clone_id"],
                    principal_id,
                    credential_id,
                    principal["runtime"],
                    principal["model"],
                    json.dumps(principal["roles"]),
                ),
                select_sql="SELECT project_id,clone_id,agent_principal_id,credential_id,runtime,"
                "model,roles,stopped_at FROM sessions WHERE id=%s",
                select_params=(principal["session_id"],),
                expected=(
                    context.project_id,
                    principal["clone_id"],
                    principal_id,
                    credential_id,
                    principal["runtime"],
                    principal["model"],
                    principal["roles"],
                    None,
                ),
                label=f"session {principal['session_id']}",
            )
            if principal["worker_roles"]:
                _insert_then_require(
                    cursor,
                    insert_sql="INSERT INTO worker_registrations(id,project_id,agent_principal_id,"
                    "device_id,runtime,model,model_family,roles,model_family_verified,available) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT DO NOTHING",
                    insert_params=(
                        principal["worker_id"],
                        context.project_id,
                        principal_id,
                        principal["device_id"],
                        principal["runtime"],
                        principal["model"],
                        principal["model_family"],
                        json.dumps(principal["worker_roles"]),
                        principal["model_family_verified"],
                        principal["available"],
                    ),
                    select_sql="SELECT project_id,agent_principal_id,device_id,runtime,model,"
                    "model_family,roles,model_family_verified,available "
                    "FROM worker_registrations WHERE id=%s",
                    select_params=(principal["worker_id"],),
                    expected=(
                        context.project_id,
                        principal_id,
                        principal["device_id"],
                        principal["runtime"],
                        principal["model"],
                        principal["model_family"],
                        principal["worker_roles"],
                        principal["model_family_verified"],
                        principal["available"],
                    ),
                    label=f"worker {principal['worker_id']}",
                )
        catalog_hash = _canonical_hash(catalog)
        event_id = f"pilot-provision:{manifest_hash}"
        audit_data = {
            "manifest_hash": manifest_hash,
            "worker_catalog_hash": catalog_hash,
            "credential_ids": sorted(tokens),
            "device_ids": sorted(device["device_id"] for device in manifest["devices"]),
            "clone_ids": sorted(clone["clone_id"] for clone in manifest["clones"]),
            "operator_device_id": authorization.device_id,
            "operator_authorization_hash": authorization.authorization_hash,
            "operator_authorization_nonce": authorization.nonce,
        }
        cursor.execute(
            "INSERT INTO audit_events(event_id,organization_id,project_id,human_principal_id,"
            "event_type,object_type,object_id,data) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb) "
            "ON CONFLICT DO NOTHING",
            (
                event_id,
                context.organization_id,
                context.project_id,
                authorization.human_principal_id,
                "pilot.identity_provisioned",
                "repository",
                context.project_id,
                json.dumps(audit_data, sort_keys=True),
            ),
        )
        observed_audit = _fetchone(
            cursor,
            "SELECT human_principal_id,data FROM audit_events WHERE event_id=%s",
            (event_id,),
        )
        observed_human = observed_audit[0] if observed_audit else None
        observed_data = observed_audit[1] if observed_audit else None
        if isinstance(observed_data, str):
            observed_data = json.loads(observed_data)
        stable_data = (
            isinstance(observed_data, dict)
            and all(
                observed_data.get(name) == audit_data[name]
                for name in (
                    "manifest_hash",
                    "worker_catalog_hash",
                    "credential_ids",
                    "device_ids",
                    "clone_ids",
                )
            )
            and observed_data.get("operator_device_id") == authorization.device_id
            and isinstance(observed_data.get("operator_authorization_hash"), str)
            and isinstance(observed_data.get("operator_authorization_nonce"), str)
            and observed_human == authorization.human_principal_id
        )
        if observed_data != audit_data and not stable_data:
            raise ProvisioningError("existing provisioning audit conflicts with the manifest")
    return catalog, tokens


def _private_bytes(path: Path, label: str) -> bytes:
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise ProvisioningError(f"{label} must be an owner-only regular file")
        return path.read_bytes().rstrip(b"\r\n")
    except OSError as exc:
        raise ProvisioningError(f"{label} is unreadable") from exc


def database_dsn(
    password_file: Path,
    *,
    host: str,
    port: int,
    user: str,
    database: str,
    sslmode: str,
) -> str:
    password = _private_bytes(password_file, "database password")
    try:
        decoded = password.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProvisioningError("database password must be UTF-8") from exc
    if len(password) < 16 or not host or any(character in host for character in "/?#@"):
        raise ProvisioningError("database connection configuration is invalid")
    identifiers = (user, database)
    if any(
        not value
        or len(value) > 63
        or not value.replace("_", "a").isalnum()
        or not (value[0].isalpha() or value[0] == "_")
        for value in identifiers
    ):
        raise ProvisioningError("database connection identifiers are invalid")
    if not 1 <= port <= 65535 or sslmode not in {
        "disable",
        "prefer",
        "require",
        "verify-ca",
        "verify-full",
    }:
        raise ProvisioningError("database connection configuration is invalid")
    encoded_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return (
        f"postgresql://{quote(user, safe='')}:{quote(decoded, safe='')}@{encoded_host}:"
        f"{port}/{quote(database, safe='')}?sslmode={sslmode}"
    )


def _write_private_idempotent(path: Path, value: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent_mode = path.parent.stat().st_mode
    if parent_mode & 0o077:
        raise ProvisioningError("credential output directory must be owner-only")
    if path.exists() or path.is_symlink():
        metadata = path.lstat()
        if (
            stat.S_ISREG(metadata.st_mode)
            and not metadata.st_mode & 0o077
            and path.read_bytes() == value
        ):
            return
        raise ProvisioningError("existing private output differs; choose a new explicit path")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _replace_private(path: Path, value: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.stat().st_mode & 0o077:
        raise ProvisioningError("credential output directory must be owner-only")
    if path.exists() or path.is_symlink():
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise ProvisioningError("existing credential output is not an owner-only file")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _private_token_outputs(
    tokens: Mapping[str, str], token_directory: Path
) -> list[tuple[Path, bytes]]:
    resolved_tokens = token_directory.resolve()
    if resolved_tokens == INSTALL_ROOT or INSTALL_ROOT in resolved_tokens.parents:
        raise ProvisioningError("raw credential files must be outside the repository")
    outputs: list[tuple[Path, bytes]] = []
    for credential_id, token in sorted(tokens.items()):
        if not isinstance(credential_id, str) or PRIVATE_OUTPUT_ID.fullmatch(credential_id) is None:
            raise ProvisioningError("credential ID is unsafe for a private output filename")
        if (
            not isinstance(token, str)
            or not token
            or not token.isascii()
            or any(ord(character) < 0x21 or ord(character) > 0x7E for character in token)
        ):
            raise ProvisioningError("credential token contains invalid material")
        token_path = token_directory / f"{credential_id}.token"
        if token_path.resolve().parent != resolved_tokens:
            raise ProvisioningError("credential output escaped its private directory")
        outputs.append((token_path, token.encode("ascii") + b"\n"))
    return outputs


def write_outputs(
    *,
    catalog: Mapping[str, Any],
    tokens: Mapping[str, str],
    catalog_path: Path,
    token_directory: Path,
) -> None:
    private_outputs = _private_token_outputs(tokens, token_directory)
    catalog_bytes = json.dumps(catalog, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    _write_private_idempotent(catalog_path, catalog_bytes)
    for token_path, token_bytes in private_outputs:
        _write_private_idempotent(token_path, token_bytes)


def write_rotated_tokens(tokens: Mapping[str, str], token_directory: Path) -> None:
    for token_path, token_bytes in _private_token_outputs(tokens, token_directory):
        _replace_private(token_path, token_bytes)


def _coordination_sessions(cursor: Any, *, context: DeploymentProfile = PILOT_BOOTSTRAP) -> Mapping[str, Any]:
    """Return the latest durable service sessions or fail on malformed state."""

    from agentic_task.session_persistence import read_head, records

    head = read_head(cursor, context.project_id)
    if head is not None:
        cursor.execute(
            "SELECT sequence FROM coordination_snapshots WHERE project_id=%s "
            "ORDER BY sequence DESC LIMIT 1", (context.project_id,),
        )
        row = cursor.fetchone()
        if row is None or row[0] != head["sequence"]:
            raise ProvisioningError("indexed coordination authority checkpoint diverged")
        return records(cursor, context.project_id, "sessions")

    cursor.execute(
        "SELECT state FROM coordination_snapshots WHERE project_id=%s "
        "ORDER BY sequence DESC LIMIT 1 FOR UPDATE",
        (context.project_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return {}
    state = row[0]
    if isinstance(state, str):
        try:
            state = json.loads(state)
        except json.JSONDecodeError as exc:
            raise ProvisioningError("coordination snapshot is invalid") from exc
    backend = state.get("backend") if isinstance(state, Mapping) else None
    coordination = backend.get("coordination") if isinstance(backend, Mapping) else None
    sessions = coordination.get("sessions") if isinstance(coordination, Mapping) else None
    if not isinstance(sessions, Mapping):
        raise ProvisioningError("coordination snapshot lacks authoritative sessions")
    return sessions


def _require_prior_session_stopped(
    sessions: Mapping[str, Any], session_id: str, *, now_epoch: float
) -> None:
    session = sessions.get(session_id)
    if session is None:
        return
    if not isinstance(session, Mapping):
        raise ProvisioningError("prior coordination session is malformed")
    status = session.get("status")
    expires_at = session.get("expires_at")
    if not isinstance(status, str) or not isinstance(expires_at, str):
        raise ProvisioningError("prior coordination session is malformed")
    try:
        expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProvisioningError("prior coordination session expiry is malformed") from exc
    if expiry.tzinfo is None or expiry.utcoffset() is None:
        raise ProvisioningError("prior coordination session expiry is malformed")
    if status == "active" and expiry.astimezone(timezone.utc).timestamp() > now_epoch:
        raise ProvisioningError("prior coordination session must be stopped or expired")
    if status not in {"active", "stopped"}:
        raise ProvisioningError("prior coordination session status is invalid")


def _rotated_session_id(authorization_hash: str, principal_id: str) -> str:
    digest = hashlib.sha256(
        f"{authorization_hash}\0{principal_id}".encode("utf-8")
    ).hexdigest()
    return f"pilot-session-{digest}"


def _require_locked_current(cursor: Any, context: DeploymentProfile) -> None:
    row = _fetchone(cursor, "SELECT organization_id,project_id,canonical_remote,git_host_repository_id,"
                    "service_identity,target_branch FROM repositories WHERE project_id=%s FOR UPDATE",
                    (context.project_id,))
    if row != context.identity:
        raise ProvisioningError("database registration conflicts with selected context")


def rotate_credentials(
    store: PostgresStore,
    manifest: Mapping[str, Any],
    signing_key: bytes,
    authorization: OperatorAuthorization,
    *,
    context: DeploymentProfile | None = None,
    ttl_seconds: int,
) -> dict[str, str]:
    """Rotate bearer material onto fresh sessions with stable credential IDs."""

    context = _manifest_context(manifest, context)
    _require_active_context(context)
    _require_authorization_context(authorization, context, "pilot.credentials.rotate", _canonical_hash(manifest))
    _require_materialized_manifest(manifest)
    manifest_hash = _canonical_hash(manifest)
    if (
        len(signing_key) < 32
        or authorization.operation != "pilot.credentials.rotate"
        or authorization.manifest_hash != manifest_hash
        or isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or not 0 < ttl_seconds <= 3600
    ):
        raise ProvisioningError("credential rotation configuration is invalid")
    tokens: dict[str, str] = {}
    prior_expiries: dict[str, int] = {}
    prior_sessions: dict[str, str] = {}
    new_sessions: dict[str, str] = {}
    with store.transaction() as cursor:
        lock_project(cursor, context.project_id)
        _require_locked_current(cursor, context)
        _consume_operator_authorization(cursor, authorization, context=context, operation="pilot.credentials.rotate", manifest_hash=manifest_hash)
        cursor.execute("SELECT clock_timestamp()")
        clock_row = cursor.fetchone()
        if clock_row is None or not isinstance(clock_row[0], datetime):
            raise ProvisioningError("database rotation clock is unavailable")
        rotation_time = clock_row[0].timestamp()
        issued_at = int(rotation_time)
        expires_at = issued_at + ttl_seconds
        coordination_sessions = _coordination_sessions(cursor, context=context)
        for principal in manifest["principals"]:
            credential_id = principal["credential_id"]
            row = _fetchone(
                cursor,
                "SELECT c.agent_principal_id,c.human_principal_id,c.project_id,"
                "c.delegation_root_id,c.token_session_id,c.roles,c.scope_hash,"
                "extract(epoch from c.expires_at)::bigint,c.revoked_at,a.enabled,"
                "h.disabled_at,d.revoked_at,s.stopped_at,s.credential_id,"
                "c.expires_at > clock_timestamp() FROM credentials c "
                "JOIN agent_principals a ON a.id=c.agent_principal_id "
                "JOIN human_principals h ON h.id=c.human_principal_id "
                "JOIN devices d ON d.id=a.device_id JOIN sessions s ON s.id=c.token_session_id "
                "WHERE c.id=%s FOR UPDATE",
                (credential_id,),
            )
            if row is None:
                raise ProvisioningError(f"credential {credential_id} is not provisioned")
            roles = row[5]
            if isinstance(roles, str):
                roles = json.loads(roles)
            prior_session_id = row[4]
            if not isinstance(prior_session_id, str) or not prior_session_id:
                raise ProvisioningError(f"credential {credential_id} session is invalid")
            current_scope = _scope_record(principal, session_id=prior_session_id, context=context)
            if (
                tuple((*row[:4], roles, row[6]))
                != (
                    principal["agent_principal_id"],
                    principal["human_principal_id"],
                    context.project_id,
                    principal["delegation_root_id"],
                    principal["roles"],
                    _canonical_hash(current_scope),
                )
                or row[8] is not None
                or row[9] is not True
                or row[10] is not None
                or row[11] is not None
                or row[12] is not None
                or row[13] != credential_id
                or row[14] is not True
                or expires_at <= int(row[7])
            ):
                raise ProvisioningError(
                    f"credential {credential_id} scope is inactive, revoked, or expired"
                )
            _require_prior_session_stopped(
                coordination_sessions, prior_session_id, now_epoch=rotation_time
            )
            new_session_id = _rotated_session_id(
                authorization.authorization_hash, principal["agent_principal_id"]
            )
            new_scope = _scope_record(principal, session_id=new_session_id, context=context)
            prior_expiries[credential_id] = int(row[7])
            prior_sessions[credential_id] = prior_session_id
            new_sessions[credential_id] = new_session_id
            cursor.execute(
                "UPDATE sessions SET stopped_at=clock_timestamp() WHERE id=%s "
                "AND stopped_at IS NULL RETURNING id",
                (prior_session_id,),
            )
            if cursor.fetchone() != (prior_session_id,):
                raise ProvisioningError(f"credential {credential_id} session stopped concurrently")
            cursor.execute(
                "INSERT INTO sessions(id,project_id,clone_id,agent_principal_id,credential_id,"
                "runtime,model,roles) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                (
                    new_session_id,
                    context.project_id,
                    principal["clone_id"],
                    principal["agent_principal_id"],
                    credential_id,
                    principal["runtime"],
                    principal["model"],
                    json.dumps(principal["roles"]),
                ),
            )
            cursor.execute(
                "UPDATE credentials SET token_session_id=%s,scope_hash=%s,"
                "issued_at=to_timestamp(%s),expires_at=to_timestamp(%s) "
                "WHERE id=%s AND revoked_at IS NULL AND expires_at > clock_timestamp() "
                "AND expires_at < to_timestamp(%s) "
                "RETURNING id",
                (
                    new_session_id,
                    _canonical_hash(new_scope),
                    issued_at,
                    expires_at,
                    credential_id,
                    expires_at,
                ),
            )
            if cursor.fetchone() != (credential_id,):
                raise ProvisioningError(f"credential {credential_id} expired during rotation")
            tokens[credential_id] = CredentialIssuer(
                signing_key, clock=lambda issued_at=issued_at: float(issued_at)
            ).issue(**new_scope, ttl_seconds=ttl_seconds)
        audit_data = {
            "manifest_hash": manifest_hash,
            "credential_ids": sorted(tokens),
            "prior_expiries": prior_expiries,
            "prior_session_ids": prior_sessions,
            "new_session_ids": new_sessions,
            "issued_at": issued_at,
            "expires_at": expires_at,
            "operator_device_id": authorization.device_id,
            "operator_authorization_hash": authorization.authorization_hash,
            "operator_authorization_nonce": authorization.nonce,
        }
        cursor.execute(
            "INSERT INTO audit_events(event_id,organization_id,project_id,human_principal_id,"
            "event_type,object_type,object_id,data) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
            (
                f"pilot-credential-rotation:{authorization.authorization_hash}",
                context.organization_id,
                context.project_id,
                authorization.human_principal_id,
                "pilot.credentials_rotated",
                "repository",
                context.project_id,
                json.dumps(audit_data, sort_keys=True),
            ),
        )
    return tokens


def rebind_repository(
    store: PostgresStore,
    manifest: Mapping[str, Any],
    authorization: OperatorAuthorization,
    *,
    context: DeploymentProfile | None = None,
    bundle_path: Path,
    policy_evidence_key: bytes,
    integration_app_id: int,
) -> dict[str, Any]:
    """Auditably rebind only the owner component of the immutable-ID pilot."""

    context = _manifest_context(manifest, context)
    _require_active_context(context)
    _require_authorization_context(authorization, context, "pilot.repository.rebind", _canonical_hash(manifest))
    _require_materialized_manifest(manifest)
    manifest_hash = _canonical_hash(manifest)
    target_remote = pilot_remote_identity(manifest["repository"]["canonical_remote"])[0]
    if (
        authorization.operation != "pilot.repository.rebind"
        or authorization.manifest_hash != manifest_hash
        or len(policy_evidence_key) < 32
        or isinstance(integration_app_id, bool)
        or not isinstance(integration_app_id, int)
        or integration_app_id <= 0
    ):
        raise ProvisioningError("repository rebind configuration is invalid")
    contract = pilot_service
    catalog = _build_catalog(manifest, context=context)

    with store.transaction() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (f"repository-rebind:{context.project_id}",),
        )
        row = _fetchone(
            cursor,
            "SELECT project_id,organization_id,service_identity,canonical_remote,"
            "git_host_repository_id,target_branch,enabled,active_policy_commit,"
            "active_policy_hash,policy_version,emergency_stopped_at "
            "FROM repositories WHERE project_id=%s FOR UPDATE",
            (context.project_id,),
        )
        if row is None:
            raise ProvisioningError("pilot registration is not provisioned")
        fields = (
            "project_id",
            "organization_id",
            "service_identity",
            "canonical_remote",
            "git_host_repository_id",
            "target_branch",
            "enabled",
            "active_policy_commit",
            "active_policy_hash",
            "policy_version",
            "emergency_stopped_at",
        )
        registration = dict(zip(fields, row, strict=True))
        current_context = _manifest_context({"organization": {"id": registration["organization_id"]},
            "repository": registration})
        _require_active_context(current_context)
        old_remote = current_context.canonical_remote
        if (
            registration["project_id"] != context.project_id
            or registration["organization_id"] != context.organization_id
            or registration["service_identity"] != context.service_identity
            or registration["git_host_repository_id"] != context.git_host_repository_id
            or registration["target_branch"] != context.target_branch
            or registration["enabled"] is not False
            or any(
                registration[name] is not None
                for name in (
                    "active_policy_commit",
                    "active_policy_hash",
                    "policy_version",
                    "emergency_stopped_at",
                )
            )
        ):
            raise ProvisioningError("pilot registration is not in a rebindable inactive state")
        if old_remote == target_remote:
            raise ProvisioningError("repository rebind target is already registered")

        cursor.execute(
            "SELECT count(*) FROM coordination_snapshots WHERE project_id=%s",
            (context.project_id,),
        )
        snapshot_row = cursor.fetchone()
        if snapshot_row != (0,):
            raise ProvisioningError("repository rebind requires an unused coordination state")

        previous_manifest = json.loads(json.dumps(manifest))
        previous_manifest["repository"]["canonical_remote"] = old_remote
        previous_catalog_hash = _canonical_hash(_build_catalog(previous_manifest, context=current_context))
        prior_audit = _fetchone(
            cursor,
            "SELECT organization_id,data FROM audit_events WHERE project_id=%s "
            "AND event_type='pilot.identity_provisioned' ORDER BY sequence DESC LIMIT 1",
            (context.project_id,),
        )
        prior_data = prior_audit[1] if prior_audit is not None else None
        if isinstance(prior_data, str):
            try:
                prior_data = json.loads(prior_data)
            except json.JSONDecodeError as exc:
                raise ProvisioningError("constitutional provisioning audit is invalid") from exc
        if (
            prior_audit is None
            or prior_audit[0] != context.organization_id
            or not isinstance(prior_data, Mapping)
            or prior_data.get("worker_catalog_hash") != previous_catalog_hash
        ):
            raise ProvisioningError("repository rebind differs from constitutional provisioning")

        _consume_operator_authorization(cursor, authorization, context=context, operation="pilot.repository.rebind", manifest_hash=manifest_hash)
        clock_row = _fetchone(cursor, "SELECT extract(epoch FROM clock_timestamp())::bigint", ())
        if clock_row is None or isinstance(clock_row[0], bool) or not isinstance(clock_row[0], int):
            raise ProvisioningError("PostgreSQL rebind clock is unavailable")
        rebind_epoch = int(clock_row[0])
        candidate_registration = {**registration, "canonical_remote": target_remote}
        try:
            evidence, policy = contract.derive_policy_evidence(
                bundle_path,
                candidate_registration,
                policy_evidence_key,
                clock=lambda: rebind_epoch,
                expected_integration_app_id=integration_app_id,
                context=context,
            )
        except Exception as exc:
            raise ProvisioningError(
                "protected policy evidence cannot authorize repository rebind"
            ) from exc
        if (
            policy is None
            or evidence.get("protected_branch_verified") is not True
            or evidence.get("canonical_remote") != target_remote
            or evidence.get("registration_matches") is not False
        ):
            raise ProvisioningError(
                "protected policy evidence cannot authorize repository rebind"
            )

        cursor.execute(
            "UPDATE repositories SET canonical_remote=%s WHERE project_id=%s "
            "AND canonical_remote=%s AND git_host_repository_id=%s AND enabled=false "
            "AND active_policy_commit IS NULL AND active_policy_hash IS NULL "
            "AND policy_version IS NULL AND emergency_stopped_at IS NULL RETURNING canonical_remote",
            (
                target_remote,
                context.project_id,
                old_remote,
                context.git_host_repository_id,
            ),
        )
        if cursor.fetchone() != (target_remote,):
            raise ProvisioningError("repository identity changed concurrently")

        catalog_hash = _canonical_hash(catalog)
        audit_data = {
            "manifest_hash": manifest_hash,
            "worker_catalog_hash": catalog_hash,
            "git_host_repository_id": context.git_host_repository_id,
            "old_canonical_remote": old_remote,
            "new_canonical_remote": target_remote,
            "policy_version": evidence["policy_version"],
            "policy_commit": evidence["policy_commit"],
            "policy_hash": evidence["policy_hash"],
            "verified_at": evidence["verified_at"],
            "expires_at": evidence["expires_at"],
            "integration_app_id": integration_app_id,
            "operator_device_id": authorization.device_id,
            "operator_authorization_hash": authorization.authorization_hash,
            "operator_authorization_nonce": authorization.nonce,
        }
        event_id = f"pilot-repository-rebound:{authorization.authorization_hash}"
        cursor.execute(
            "INSERT INTO audit_events(event_id,organization_id,project_id,human_principal_id,"
            "event_type,object_type,object_id,data) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
            (
                event_id,
                context.organization_id,
                context.project_id,
                authorization.human_principal_id,
                "pilot.repository_rebound",
                "repository",
                context.project_id,
                json.dumps(audit_data, sort_keys=True),
            ),
        )
        observed = _fetchone(
            cursor,
            "SELECT canonical_remote FROM repositories WHERE project_id=%s",
            (context.project_id,),
        )
        audit = _fetchone(
            cursor,
            "SELECT organization_id,project_id,human_principal_id,event_type,object_type,"
            "object_id,data FROM audit_events WHERE event_id=%s",
            (event_id,),
        )
        observed_data = audit[6] if audit is not None else None
        if isinstance(observed_data, str):
            observed_data = json.loads(observed_data)
        if (
            observed != (target_remote,)
            or audit is None
            or tuple(audit[:6])
            != (
                context.organization_id,
                context.project_id,
                authorization.human_principal_id,
                "pilot.repository_rebound",
                "repository",
                context.project_id,
            )
            or observed_data != audit_data
        ):
            raise ProvisioningError("repository rebind audit did not commit exactly")
    return catalog


def activate_registration(
    store: PostgresStore,
    *,
    context: DeploymentProfile | None = None,
    authorization: OperatorAuthorization,
    manifest_hash: str,
    bundle_path: Path,
    policy_evidence_key: bytes,
    integration_app_id: int,
) -> dict[str, Any]:
    """Activate only the exact freshly verified policy and append an audit event."""

    if context is None:
        try:
            context = pilot_context(authorization.manifest_identity[2])
        except (DeploymentProfileError, IndexError) as exc:
            raise ProvisioningError("operator authorization has invalid repository identity") from exc
    _require_active_context(context)
    _require_authorization_context(authorization, context, "pilot.policy.activate", manifest_hash)
    if (
        authorization.operation != "pilot.policy.activate"
        or authorization.manifest_hash != manifest_hash
    ):
        raise ProvisioningError("operator authorization does not permit activation")
    contract = pilot_service
    with store.transaction() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"activate:{context.project_id}",))
        row = _fetchone(
            cursor,
            "SELECT project_id,organization_id,service_identity,canonical_remote,"
            "git_host_repository_id,target_branch,enabled,active_policy_commit,"
            "active_policy_hash,policy_version,emergency_stopped_at "
            "FROM repositories WHERE project_id=%s FOR UPDATE",
            (context.project_id,),
        )
        if row is None:
            raise ProvisioningError("pilot registration disappeared during activation")
        fields = (
            "project_id",
            "organization_id",
            "service_identity",
            "canonical_remote",
            "git_host_repository_id",
            "target_branch",
            "enabled",
            "active_policy_commit",
            "active_policy_hash",
            "policy_version",
            "emergency_stopped_at",
        )
        registration = dict(zip(fields, row, strict=True))
        try:
            pilot_service._require_database_registration_scope(registration, context=context)
        except pilot_service.ConfigurationError as exc:
            raise ProvisioningError(str(exc)) from exc
        _consume_operator_authorization(cursor, authorization, context=context,
            operation="pilot.policy.activate", manifest_hash=manifest_hash)
        clock_row = _fetchone(cursor, "SELECT extract(epoch FROM clock_timestamp())::bigint", ())
        if clock_row is None or isinstance(clock_row[0], bool) or not isinstance(clock_row[0], int):
            raise ProvisioningError("PostgreSQL activation clock is unavailable")
        activation_epoch = int(clock_row[0])
        try:
            evidence, policy = contract.derive_policy_evidence(
                bundle_path,
                registration,
                policy_evidence_key,
                clock=lambda: activation_epoch,
                expected_integration_app_id=integration_app_id,
                context=context,
            )
        except Exception as exc:
            raise ProvisioningError(
                "protected policy evidence cannot authorize activation"
            ) from exc
        if policy is None or evidence.get("protected_branch_verified") is not True:
            raise ProvisioningError("protected policy evidence cannot authorize activation")
        policy_version = evidence["policy_version"]
        policy_commit = evidence["policy_commit"]
        policy_hash = evidence["policy_hash"]
        exact_activation = (True, policy_commit, policy_hash, policy_version, None)
        event_id = f"pilot-policy-activated:{policy_commit}:{policy_hash}"
        audit_data = {
            "policy_version": policy_version,
            "policy_commit": policy_commit,
            "policy_hash": policy_hash,
            "verified_at": evidence["verified_at"],
            "expires_at": evidence["expires_at"],
            "integration_app_id": integration_app_id,
            "operator_device_id": authorization.device_id,
            "operator_authorization_hash": authorization.authorization_hash,
            "operator_authorization_nonce": authorization.nonce,
        }
        activation_row = tuple(row[6:])
        existing_audit = _fetchone(
            cursor,
            "SELECT organization_id,project_id,human_principal_id,event_type,object_type,"
            "object_id,data "
            "FROM audit_events WHERE event_id=%s",
            (event_id,),
        )
        already_active = activation_row == exact_activation
        if not already_active:
            if activation_row[0] is not False or any(
                value is not None for value in activation_row[1:]
            ):
                raise ProvisioningError("pilot registration has conflicting activation state")
            if existing_audit is not None:
                raise ProvisioningError("pilot policy has a prior conflicting activation audit")
            cursor.execute(
                "UPDATE repositories SET enabled=true,active_policy_commit=%s,"
                "active_policy_hash=%s,policy_version=%s WHERE project_id=%s AND enabled=false "
                "AND emergency_stopped_at IS NULL",
                (policy_commit, policy_hash, policy_version, context.project_id),
            )
            updated = _fetchone(
                cursor,
                "SELECT enabled,active_policy_commit,active_policy_hash,policy_version,"
                "emergency_stopped_at FROM repositories WHERE project_id=%s",
                (context.project_id,),
            )
            if updated != exact_activation:
                raise ProvisioningError("pilot registration activation did not commit exactly")
            cursor.execute(
                "INSERT INTO audit_events(event_id,organization_id,project_id,human_principal_id,"
                "event_type,object_type,object_id,data) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                (
                    event_id,
                    context.organization_id,
                    context.project_id,
                    authorization.human_principal_id,
                    "pilot.policy_activated",
                    "repository",
                    context.project_id,
                    json.dumps(audit_data, sort_keys=True),
                ),
            )
        observed_audit = _fetchone(
            cursor,
            "SELECT organization_id,project_id,human_principal_id,event_type,object_type,"
            "object_id,data "
            "FROM audit_events WHERE event_id=%s",
            (event_id,),
        )
        expected_audit_binding = (
            context.organization_id,
            context.project_id,
            authorization.human_principal_id,
            "pilot.policy_activated",
            "repository",
            context.project_id,
        )
        if observed_audit is None or tuple(observed_audit[:6]) != expected_audit_binding:
            raise ProvisioningError("existing activation audit conflicts with protected evidence")
        observed_data = observed_audit[6]
        if isinstance(observed_data, str):
            observed_data = json.loads(observed_data)
        exact_audit = observed_data == audit_data
        stable_audit = (
            already_active
            and isinstance(observed_data, dict)
            and set(observed_data) == set(audit_data)
            and all(
                observed_data.get(name) == audit_data[name]
                for name in (
                    "policy_version",
                    "policy_commit",
                    "policy_hash",
                    "integration_app_id",
                )
            )
            and observed_data.get("operator_device_id") == authorization.device_id
            and isinstance(observed_data.get("operator_authorization_hash"), str)
            and isinstance(observed_data.get("operator_authorization_nonce"), str)
            and isinstance(observed_data.get("verified_at"), int)
            and not isinstance(observed_data.get("verified_at"), bool)
            and isinstance(observed_data.get("expires_at"), int)
            and not isinstance(observed_data.get("expires_at"), bool)
            and 0 < observed_data["expires_at"] - observed_data["verified_at"] <= 300
        )
        if not exact_audit and not stable_audit:
            raise ProvisioningError("existing activation audit conflicts with protected evidence")
    return evidence


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--signing-key-file", type=Path)
    parser.add_argument("--worker-catalog-output", type=Path)
    parser.add_argument("--token-directory", type=Path)
    parser.add_argument("--ttl-seconds", type=int, default=300)
    parser.add_argument("--db-password-file", type=Path, required=True)
    parser.add_argument("--db-host", default="127.0.0.1")
    parser.add_argument("--db-port", type=int, default=5432)
    parser.add_argument("--db-user", default="agentic_migrator")
    parser.add_argument("--db-name", default="agentic_governance")
    parser.add_argument("--db-sslmode", default="require")
    parser.add_argument("--activate-policy-bundle", type=Path)
    parser.add_argument("--policy-evidence-key-file", type=Path)
    parser.add_argument("--integration-app-id", type=int)
    parser.add_argument("--provision-authorization", type=Path)
    parser.add_argument("--activation-authorization", type=Path)
    parser.add_argument("--rotate-credentials", action="store_true")
    parser.add_argument("--rotation-authorization", type=Path)
    parser.add_argument("--rebind-policy-bundle", type=Path)
    parser.add_argument("--rebind-authorization", type=Path)
    parser.add_argument("--rebind-worker-catalog-output", type=Path)
    arguments = parser.parse_args(argv)
    activated = False
    try:
        manifest = load_manifest(arguments.manifest)
        store = PostgresStore(
            database_dsn(
                arguments.db_password_file,
                host=arguments.db_host,
                port=arguments.db_port,
                user=arguments.db_user,
                database=arguments.db_name,
                sslmode=arguments.db_sslmode,
            )
        )
        migration_dir = Path(os.environ.get("AGENTIC_MIGRATION_DIR", ""))
        if not migration_dir.is_absolute() or not migration_dir.is_dir():
            raise ProvisioningError("AGENTIC_MIGRATION_DIR is unavailable")
        store.apply_migrations(migration_dir)
        now_epoch = int(datetime.now(timezone.utc).timestamp())
        rebind_arguments = (
            arguments.rebind_policy_bundle,
            arguments.rebind_authorization,
            arguments.rebind_worker_catalog_output,
            arguments.policy_evidence_key_file,
            arguments.integration_app_id,
        )
        if any(value is not None for value in rebind_arguments):
            if (
                any(value is None for value in rebind_arguments)
                or arguments.rotate_credentials
                or arguments.signing_key_file is not None
                or arguments.token_directory is not None
                or any(
                    value is not None
                    for value in (
                        arguments.provision_authorization,
                        arguments.worker_catalog_output,
                        arguments.activate_policy_bundle,
                        arguments.activation_authorization,
                        arguments.rotation_authorization,
                    )
                )
            ):
                raise ProvisioningError(
                    "repository rebind requires only its fresh policy evidence, App ID, "
                    "offline authorization, and catalog output"
                )
            assert arguments.rebind_policy_bundle is not None
            assert arguments.rebind_authorization is not None
            assert arguments.rebind_worker_catalog_output is not None
            assert arguments.policy_evidence_key_file is not None
            assert arguments.integration_app_id is not None
            policy_key = _private_bytes(
                arguments.policy_evidence_key_file, "policy evidence key"
            )
            rebind_authorization = verify_operator_authorization(
                load_operator_authorization(arguments.rebind_authorization),
                manifest,
                operation="pilot.repository.rebind",
                now_epoch=now_epoch,
            )
            expected_catalog = _build_catalog(manifest)
            _write_private_idempotent(
                arguments.rebind_worker_catalog_output,
                json.dumps(expected_catalog, indent=2, sort_keys=True).encode("utf-8") + b"\n",
            )
            catalog = rebind_repository(
                store,
                manifest,
                rebind_authorization,
                bundle_path=arguments.rebind_policy_bundle,
                policy_evidence_key=policy_key,
                integration_app_id=arguments.integration_app_id,
            )
            if catalog != expected_catalog:
                raise ProvisioningError("repository rebind returned another catalog")
            print(
                "rebound the immutable-ID pilot repository and wrote its audited catalog; "
                "no external system was changed"
            )
            return 0
        if arguments.rotate_credentials:
            if (
                arguments.rotation_authorization is None
                or arguments.signing_key_file is None
                or arguments.token_directory is None
                or arguments.provision_authorization is not None
                or arguments.worker_catalog_output is not None
                or any(
                    value is not None
                    for value in (
                        arguments.activate_policy_bundle,
                        arguments.policy_evidence_key_file,
                        arguments.integration_app_id,
                        arguments.activation_authorization,
                    )
                )
            ):
                raise ProvisioningError(
                    "rotation requires only its offline authorization and token directory"
                )
            rotation_authorization = verify_operator_authorization(
                load_operator_authorization(arguments.rotation_authorization),
                manifest,
                operation="pilot.credentials.rotate",
                now_epoch=now_epoch,
            )
            signing_key = _private_bytes(arguments.signing_key_file, "service signing key")
            tokens = rotate_credentials(
                store,
                manifest,
                signing_key,
                rotation_authorization,
                ttl_seconds=arguments.ttl_seconds,
            )
            write_rotated_tokens(tokens, arguments.token_directory)
            print(
                f"rotated {len(tokens)} pilot credentials; raw values were written only "
                "to private files"
            )
            return 0
        activation_arguments = (
            arguments.activate_policy_bundle,
            arguments.policy_evidence_key_file,
            arguments.integration_app_id,
            arguments.activation_authorization,
        )
        if any(value is not None for value in activation_arguments) and (
            arguments.provision_authorization is None
        ):
            if (
                any(value is None for value in activation_arguments)
                or arguments.signing_key_file is None
                or arguments.worker_catalog_output is not None
                or arguments.token_directory is not None
                or arguments.rotate_credentials
                or arguments.rotation_authorization is not None
            ):
                raise ProvisioningError(
                    "standalone policy activation requires only the service signing "
                    "key, bundle, evidence key, App ID, and activation authorization"
                )
            assert arguments.activate_policy_bundle is not None
            assert arguments.policy_evidence_key_file is not None
            assert arguments.integration_app_id is not None
            assert arguments.activation_authorization is not None
            service_key = _private_bytes(
                arguments.signing_key_file, "service signing key"
            )
            policy_key = _private_bytes(
                arguments.policy_evidence_key_file, "policy evidence key"
            )
            if policy_key == service_key:
                raise ProvisioningError(
                    "service and policy-evidence signing keys must be distinct"
                )
            activation_authorization = verify_operator_authorization(
                load_operator_authorization(arguments.activation_authorization),
                manifest,
                operation="pilot.policy.activate",
                now_epoch=int(datetime.now(timezone.utc).timestamp()),
            )
            activate_registration(
                store,
                authorization=activation_authorization,
                manifest_hash=_canonical_hash(manifest),
                bundle_path=arguments.activate_policy_bundle,
                policy_evidence_key=policy_key,
                integration_app_id=arguments.integration_app_id,
            )
            print("activated the exact signed policy registration")
            return 0
        if (
            arguments.provision_authorization is None
            or arguments.worker_catalog_output is None
            or arguments.signing_key_file is None
            or arguments.token_directory is None
        ):
            raise ProvisioningError(
                "provisioning requires its signing key, token directory, offline "
                "authorization, and worker catalog output"
            )
        signing_key = _private_bytes(arguments.signing_key_file, "service signing key")
        provision_authorization = verify_operator_authorization(
            load_operator_authorization(arguments.provision_authorization),
            manifest,
            operation="pilot.identity.provision",
            now_epoch=now_epoch,
        )
        catalog, tokens = provision(
            store,
            manifest,
            signing_key,
            provision_authorization,
            ttl_seconds=arguments.ttl_seconds,
            now_epoch=now_epoch,
        )
        write_outputs(
            catalog=catalog,
            tokens=tokens,
            catalog_path=arguments.worker_catalog_output,
            token_directory=arguments.token_directory,
        )
        activation_arguments = (
            arguments.activate_policy_bundle,
            arguments.policy_evidence_key_file,
            arguments.integration_app_id,
            arguments.activation_authorization,
        )
        if any(value is not None for value in activation_arguments):
            if any(value is None for value in activation_arguments):
                raise ProvisioningError(
                    "policy activation requires bundle, evidence key, App ID, and authorization"
                )
            assert arguments.activate_policy_bundle is not None
            assert arguments.policy_evidence_key_file is not None
            assert arguments.integration_app_id is not None
            assert arguments.activation_authorization is not None
            policy_key = _private_bytes(arguments.policy_evidence_key_file, "policy evidence key")
            if policy_key == signing_key:
                raise ProvisioningError("service and policy-evidence signing keys must be distinct")
            activation_authorization = verify_operator_authorization(
                load_operator_authorization(arguments.activation_authorization),
                manifest,
                operation="pilot.policy.activate",
                now_epoch=int(datetime.now(timezone.utc).timestamp()),
            )
            activate_registration(
                store,
                authorization=activation_authorization,
                manifest_hash=_canonical_hash(manifest),
                bundle_path=arguments.activate_policy_bundle,
                policy_evidence_key=policy_key,
                integration_app_id=arguments.integration_app_id,
            )
            activated = True
    except ProvisioningError as exc:
        print(f"pilot provisioning failed: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"pilot provisioning failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    outcome = f"provisioned {len(tokens)} pilot credentials"
    if activated:
        outcome += "; activated the exact signed policy registration"
    print(f"{outcome}; raw values were written only to private files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
