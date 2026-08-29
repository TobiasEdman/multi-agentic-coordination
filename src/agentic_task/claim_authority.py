"""Canonical service-owned task-claim authority evidence."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import re
from typing import Any, Mapping

from agentic_task.vendor_identity import RUNTIME_VENDORS


CLAIM_AUTHORITY_FIELDS = frozenset(
    {
        "schema_version",
        "authority",
        "project_id",
        "task_id",
        "claim_id",
        "claim_version",
        "fencing_token",
        "lease_expires_at",
        "handoff_id",
        "handoff_commit_sha",
        "handoff_paths_sha256",
        "status",
        "agent_principal_id",
        "session_id",
        "runtime",
        "vendor",
        "claimed_at",
    }
)
_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_HASH_RE = re.compile(r"[0-9a-f]{64}\Z")
_IDENTIFIER_RE = re.compile(r"[^\x00-\x20\x7f]{1,200}\Z")


class ClaimAuthorityError(ValueError):
    """A service claim subject is malformed or internally inconsistent."""


def _timestamp(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ClaimAuthorityError(f"{field} is not an exact UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ClaimAuthorityError(f"{field} is not an exact UTC timestamp") from exc
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise ClaimAuthorityError(f"{field} is not an exact UTC timestamp")
    return value


def canonical_claim_authority(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and return one JSON-canonical service claim subject."""

    if not isinstance(value, Mapping) or set(value) != CLAIM_AUTHORITY_FIELDS:
        raise ClaimAuthorityError("claim authority has an unexpected field set")
    result = dict(value)
    if result.get("schema_version") != "1":
        raise ClaimAuthorityError("claim authority schema version is unsupported")
    if result.get("authority") != "service-database":
        raise ClaimAuthorityError("claim authority source is unsupported")
    if result.get("status") != "handed_off":
        raise ClaimAuthorityError("claim authority is not handed off")
    if not isinstance(result.get("task_id"), str) or _IDENTIFIER_RE.fullmatch(
        result["task_id"]
    ) is None:
        raise ClaimAuthorityError("claim authority task ID is invalid")
    token = result.get("fencing_token")
    if isinstance(token, bool) or not isinstance(token, int) or token <= 0:
        raise ClaimAuthorityError("claim authority fencing token is invalid")
    if result.get("claim_version") != f"fencing:{token}":
        raise ClaimAuthorityError("claim authority version does not match its CAS token")
    for field in (
        "project_id",
        "claim_id",
        "handoff_id",
        "agent_principal_id",
        "session_id",
        "runtime",
        "vendor",
    ):
        item = result.get(field)
        if not isinstance(item, str) or _IDENTIFIER_RE.fullmatch(item) is None:
            raise ClaimAuthorityError(f"claim authority {field} is invalid")
    runtime = str(result["runtime"])
    if RUNTIME_VENDORS.get(runtime) != result["vendor"]:
        raise ClaimAuthorityError("claim authority runtime/vendor binding is invalid")
    if not isinstance(result.get("handoff_commit_sha"), str) or _SHA_RE.fullmatch(
        result["handoff_commit_sha"]
    ) is None:
        raise ClaimAuthorityError("claim authority handoff commit is invalid")
    if not isinstance(result.get("handoff_paths_sha256"), str) or _HASH_RE.fullmatch(
        result["handoff_paths_sha256"]
    ) is None:
        raise ClaimAuthorityError("claim authority handoff path digest is invalid")
    _timestamp(result.get("claimed_at"), "claimed_at")
    _timestamp(result.get("lease_expires_at"), "lease_expires_at")
    encoded = json.dumps(result, allow_nan=False, sort_keys=True, separators=(",", ":"))
    decoded = json.loads(encoded)
    if not isinstance(decoded, dict):  # pragma: no cover - guarded above
        raise ClaimAuthorityError("claim authority is not a JSON object")
    return decoded


def claim_authority_json(value: Mapping[str, Any]) -> str:
    return json.dumps(
        canonical_claim_authority(value),
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def claim_authority_digest(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(claim_authority_json(value).encode()).hexdigest()
