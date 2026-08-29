"""Canonical active-binding receipt shared by host, service, and pre-write hook."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from typing import Any


ACTIVE_BINDING_SCHEMA_VERSION = "1.0"
ACTIVE_BINDING_SIGNATURE_ALGORITHM = "hmac-sha256-v1"
ACTIVE_BINDING_SIGNATURE_DOMAIN = b"multi-agentic-active-binding-v1\0"

ACTIVE_BINDING_BASE_FIELDS = frozenset(
    {
        "schema_version",
        "repository_root",
        "organization_id",
        "project_id",
        "canonical_remote",
        "git_host_repository_id",
        "service_identity",
        "target_branch",
        "policy_version",
        "policy_commit",
        "policy_hash",
        "adapter_sha256",
        "git_executable",
        "git_sha256",
        "allowed_read_tools",
    }
)

ACTIVE_BINDING_RECEIPT_FIELDS = frozenset(
    {
        *ACTIVE_BINDING_BASE_FIELDS,
        "active_binding_id",
        "active_binding_sha256",
        "active_binding_signature_algorithm",
        "active_binding_signing_key_id",
        "active_binding_signature",
        "active_binding_registered_at",
        "active_binding_expires_at",
        "active_binding_status",
        "bound_agent_principal_id",
        "bound_human_principal_id",
        "bound_delegation_root_id",
        "bound_session_id",
        "bound_credential_id",
    }
)

ACTIVE_BINDING_SIGNED_ENVELOPE_FIELDS = frozenset(
    {
        "active_binding_id",
        "active_binding_sha256",
        "active_binding_signature_algorithm",
        "active_binding_signing_key_id",
        "active_binding_registered_at",
        "active_binding_expires_at",
        "active_binding_status",
        "bound_agent_principal_id",
        "bound_human_principal_id",
        "bound_delegation_root_id",
        "bound_session_id",
        "bound_credential_id",
    }
)


def _canonical_json_bytes(value: Mapping[str, Any]) -> bytes:
    """Encode one JSON object exactly; callers validate its semantic fields."""

    return json.dumps(
        dict(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def active_binding_base(receipt_or_binding: Mapping[str, Any]) -> dict[str, Any]:
    """Return the exact base object covered by ``active_binding_sha256``."""

    if not ACTIVE_BINDING_BASE_FIELDS.issubset(receipt_or_binding):
        missing = sorted(ACTIVE_BINDING_BASE_FIELDS - set(receipt_or_binding))
        raise ValueError(f"active binding is missing fields: {', '.join(missing)}")
    return {field: receipt_or_binding[field] for field in ACTIVE_BINDING_BASE_FIELDS}


def active_binding_sha256(receipt_or_binding: Mapping[str, Any]) -> str:
    """Digest the canonical host/runtime/policy binding, excluding its receipt."""

    return hashlib.sha256(
        _canonical_json_bytes(active_binding_base(receipt_or_binding))
    ).hexdigest()


def active_binding_signed_payload(receipt: Mapping[str, Any]) -> bytes:
    """Return the canonical service envelope covered by its opaque signature."""

    if not ACTIVE_BINDING_SIGNED_ENVELOPE_FIELDS.issubset(receipt):
        missing = sorted(ACTIVE_BINDING_SIGNED_ENVELOPE_FIELDS - set(receipt))
        raise ValueError(f"active binding receipt is missing fields: {', '.join(missing)}")
    envelope = {
        field: receipt[field] for field in ACTIVE_BINDING_SIGNED_ENVELOPE_FIELDS
    }
    return ACTIVE_BINDING_SIGNATURE_DOMAIN + _canonical_json_bytes(envelope)


__all__ = [
    "ACTIVE_BINDING_BASE_FIELDS",
    "ACTIVE_BINDING_RECEIPT_FIELDS",
    "ACTIVE_BINDING_SCHEMA_VERSION",
    "ACTIVE_BINDING_SIGNATURE_ALGORITHM",
    "ACTIVE_BINDING_SIGNATURE_DOMAIN",
    "ACTIVE_BINDING_SIGNED_ENVELOPE_FIELDS",
    "active_binding_base",
    "active_binding_sha256",
    "active_binding_signed_payload",
]
