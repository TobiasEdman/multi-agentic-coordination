"""Pure personal-policy structure checks and separate synthetic fixture envelopes.

Nothing here authenticates collection or grants operational authority. See
``docs/specs/personal-repository-protection-evidence.md`` for the closed schema.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
import hashlib
import hmac
import json
import math
import re
from typing import Any

from jsonschema import ValidationError

from agentic_task.deployment_profile import DeploymentProfile, DeploymentProfileError
from agentic_task.governance_policy import validate_policy


PERSONAL_SELECTOR = "personal-update-ruleset-plus-classic-v1"
SNAPSHOT_VERSION = "personal-ruleset-snapshot-v1"
FIXTURE_VERSION = "personal-policy-synthetic-fixture-v1"
FIXTURE_DOMAIN = b"multi-agentic-personal-policy-synthetic-fixture-v1\0"
MAX_JSON_BYTES = 1_048_576
MAX_CONTAINER_DEPTH = 32
MAX_JSON_ITEMS = 10_000
MAX_FIXTURE_TTL = 300
_REF = "refs/heads/main"
_POLICY_KEYS = {"commit", "blob_sha", "canonical_hash", "raw_json"}
_ENUM_KEYS = {"id", "source_type", "source", "target", "enforcement"}
_ENVELOPE_KEYS = {
    "schema_version",
    "provenance",
    "context",
    "context_digest",
    "selector",
    "integration_app",
    "repository_owner",
    "target",
    "snapshot",
    "snapshot_digest",
    "policy",
    "created_at",
    "expires_at",
    "signature",
}


class PersonalPolicyError(ValueError):
    """Supplied personal-policy structures or fixture bindings are invalid."""


@dataclass(frozen=True, slots=True)
class PersonalStructuralProof:
    """Immutable consistency result, never authenticated or active evidence."""

    context_digest: str
    snapshot_digest: str
    policy_commit: str
    policy_blob_sha: str
    policy_hash: str
    snapshot_bytes: bytes
    policy_bytes: bytes
    raw_policy_bytes: bytes


def _raw_bytes(raw: bytes | str) -> bytes:
    if type(raw) is str:
        # UTF-8 is never shorter than this; refuse huge text before encoding it.
        if len(raw) > MAX_JSON_BYTES:
            raise PersonalPolicyError("JSON exceeds byte limit")
        try:
            encoded = raw.encode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise PersonalPolicyError("JSON contains invalid Unicode") from exc
    elif type(raw) is bytes:
        encoded = raw
    else:
        raise PersonalPolicyError("raw JSON must be UTF-8 bytes or text")
    if len(encoded) > MAX_JSON_BYTES:
        raise PersonalPolicyError("JSON exceeds byte limit")
    return encoded


def _clone_json(value: object, *, canonical_budget: bool = True) -> Any:
    """Bound and detach values before encoding; raw parsing has its own budget."""
    active: set[int] = set()
    items = 0
    encoded_size = 0

    def spend(size: int) -> None:
        nonlocal encoded_size
        if canonical_budget:
            encoded_size += size
            if encoded_size > MAX_JSON_BYTES:
                raise PersonalPolicyError("canonical JSON exceeds byte limit")

    def string_size(item: str) -> int:
        # Even the cheapest UTF-8/canonical spelling cannot fit a longer string.
        # Check before encoding or scanning a caller-owned large string.
        if len(item) > MAX_JSON_BYTES:
            raise PersonalPolicyError("JSON string exceeds byte limit")
        size = 2  # Quotes; ensure_ascii=True makes all emitted bytes ASCII.
        remaining = MAX_JSON_BYTES - encoded_size
        for character in item:
            codepoint = ord(character)
            if 0xD800 <= codepoint <= 0xDFFF:
                raise PersonalPolicyError("JSON contains invalid Unicode")
            if codepoint in (0x22, 0x5C, 0x08, 0x0C, 0x0A, 0x0D, 0x09):
                size += 2
            elif 0x20 <= codepoint <= 0x7E:
                size += 1
            elif codepoint <= 0xFFFF:
                size += 6
            else:
                size += 12  # Escaped UTF-16 surrogate pair for a non-BMP scalar.
            if canonical_budget and size > remaining:
                raise PersonalPolicyError("canonical JSON exceeds byte limit")
        return size

    def scalar_size(item: int | float) -> int:
        if type(item) is int and item.bit_length() > (MAX_JSON_BYTES - encoded_size) * 4:
            # A decimal digit encodes fewer than four bits. This cheap lower
            # bound prevents arbitrarily large integer-to-text allocations.
            raise PersonalPolicyError("canonical JSON exceeds byte limit")
        try:
            # Retain Python JSON's exact finite numeric spelling and its own
            # integer conversion guard. The bit bound limits this one chunk.
            return len(json.dumps(item, allow_nan=False))
        except (ValueError, TypeError) as exc:
            raise PersonalPolicyError("JSON cannot be canonically encoded") from exc

    def walk(item: object, depth: int) -> Any:
        nonlocal items
        if isinstance(item, Mapping) or type(item) is list:
            if depth + 1 > MAX_CONTAINER_DEPTH:
                raise PersonalPolicyError("JSON exceeds container depth limit")
            identity = id(item)
            if identity in active:
                raise PersonalPolicyError("JSON contains a cycle")
            active.add(identity)
            items += len(item)
            if items > MAX_JSON_ITEMS:
                raise PersonalPolicyError("JSON exceeds member and element limit")
            # Braces/brackets, separators, and (for objects) one colon per key.
            spend(2 + max(0, len(item) - 1) + (len(item) if isinstance(item, Mapping) else 0))
            try:
                if isinstance(item, Mapping):
                    result = {}
                    for key, child in item.items():
                        if type(key) is not str:
                            raise PersonalPolicyError("JSON object keys must be strings")
                        walk(key, depth + 1)
                        result[key] = walk(child, depth + 1)
                    return result
                return [walk(child, depth + 1) for child in item]
            finally:
                active.remove(identity)
        if type(item) is str:
            spend(string_size(item))
            return item
        if item is None or type(item) is bool:
            spend(4 if item is None or item is True else 5)
            return item
        if type(item) is int or (type(item) is float and math.isfinite(item)):
            if canonical_budget:
                spend(scalar_size(item))
            return item
        raise PersonalPolicyError("JSON contains unsupported or non-finite value")

    return walk(value, 0)


def _encode(value: object) -> bytes:
    output = bytearray()
    try:
        encoder = json.JSONEncoder(
            sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )
        # The budgeted traversal above bounds every scalar before iterencode
        # can allocate its chunk; this second bound protects accumulation too.
        for chunk in encoder.iterencode(value):
            if len(output) + len(chunk) > MAX_JSON_BYTES:
                raise PersonalPolicyError("canonical JSON exceeds byte limit")
            output.extend(chunk.encode("utf-8"))
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        if isinstance(exc, PersonalPolicyError):
            raise
        raise PersonalPolicyError("JSON cannot be canonically encoded") from exc
    return bytes(output)


def canonical_personal_json(value: object) -> bytes:
    """Bounded canonical JSON; see the spec for Unicode/numeric semantics."""
    return _encode(_clone_json(value))


def parse_personal_json(raw: bytes | str) -> Any:
    """Reject duplicate fields and enforce bounds before shape validation."""
    encoded = _raw_bytes(raw)
    try:
        text = encoded.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise PersonalPolicyError("JSON is not valid UTF-8") from exc
    # A lexical preflight bounds parser nesting without mistaking quoted braces.
    depth, quoted, escaped = 0, False, False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > MAX_CONTAINER_DEPTH:
                raise PersonalPolicyError("JSON exceeds container depth limit")
        elif char in "]}":
            depth -= 1

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise PersonalPolicyError("JSON contains duplicate key")
            result[key] = value
        return result

    def nonfinite(_value: str) -> Any:
        raise PersonalPolicyError("JSON contains non-finite number")

    try:
        parsed = json.loads(text, object_pairs_hook=unique, parse_constant=nonfinite)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, PersonalPolicyError):
            raise
        raise PersonalPolicyError("invalid JSON") from exc
    return _clone_json(parsed, canonical_budget=False)


def _object(value: object, keys: set[str], label: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise PersonalPolicyError(f"{label} has missing or unknown fields")
    return value


def _integer(value: object, label: str, *, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise PersonalPolicyError(f"{label} must be a strict integer >= {minimum}")
    return value


def _sha(value: object, label: str, size: int = 40) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{%d}" % size, value) is None:
        raise PersonalPolicyError(f"{label} is not a lowercase SHA identifier")
    return value


def _equal(actual: object, expected: object, label: str) -> None:
    # Canonical equality distinguishes 1/1.0 and true/1 as well as whole records.
    if canonical_personal_json(actual) != canonical_personal_json(expected):
        raise PersonalPolicyError(f"{label} mismatch")


def _context(context: DeploymentProfile) -> dict[str, Any]:
    if type(context) is not DeploymentProfile:
        raise PersonalPolicyError("explicit DeploymentProfile is required")
    value = _clone_json(context.to_dict())
    try:
        # Do not trust a dataclass object whose fields were tampered with.
        checked = DeploymentProfile.from_mapping(value)
    except DeploymentProfileError as exc:
        raise PersonalPolicyError("invalid deployment context") from exc
    if checked.protection_selector != PERSONAL_SELECTOR or checked.target_branch != "main":
        raise PersonalPolicyError("personal selector and main target are required")
    canonical_personal_json(value)
    return value


def parse_personal_context(raw: bytes | str) -> DeploymentProfile:
    """Duplicate-safe raw context boundary; no trusted profile loader."""
    value = parse_personal_json(raw)
    try:
        context = DeploymentProfile.from_mapping(value)
    except (DeploymentProfileError, TypeError) as exc:
        raise PersonalPolicyError("invalid deployment context") from exc
    _context(context)
    return context


def _repository(value: object, context: DeploymentProfile) -> dict[str, Any]:
    repo = _object(value, {"id", "full_name", "private", "default_branch", "owner"}, "repository")
    _integer(repo["id"], "repository ID")
    owner = _object(repo["owner"], {"id", "login", "type"}, "owner")
    _integer(owner["id"], "owner ID")
    if (
        str(repo["id"]) != context.git_host_repository_id
        or repo["full_name"] != f"{context.github_owner}/{context.github_repository}"
        or repo["private"] is not True
        or repo["default_branch"] != "main"
        or owner["login"] != context.github_owner
        or owner["type"] != "User"
    ):
        raise PersonalPolicyError("repository identity mismatch")
    return repo


def _app(value: object, context: DeploymentProfile, expected_id: int) -> None:
    app = _object(value, {"id", "slug"}, "Integration App")
    _integer(app["id"], "observed App ID")
    if app["id"] != expected_id or app["slug"] != context.integration_app_slug:
        raise PersonalPolicyError("Integration App mismatch")


def _classic(value: object, context: DeploymentProfile, app_id: int) -> None:
    classic = _object(
        value,
        {
            "restrictions",
            "required_pull_request_reviews",
            "required_status_checks",
            "enforce_admins",
            "allow_force_pushes",
            "allow_deletions",
        },
        "classic safeguards",
    )
    if classic["restrictions"] is not None or classic["required_pull_request_reviews"] is not None:
        raise PersonalPolicyError("classic restrictions and review gate must be null")
    status = _object(
        classic["required_status_checks"], {"strict", "contexts", "checks"}, "status checks"
    )
    if (
        status["strict"] is not True
        or status["contexts"] != []
        or type(status["contexts"]) is not list
    ):
        raise PersonalPolicyError("strict checks with empty name-only contexts are required")
    if type(status["checks"]) is not list:
        raise PersonalPolicyError("checks must be an array")
    observed = {}
    for item in status["checks"]:
        check = _object(item, {"context", "app_id"}, "check")
        name = check["context"]
        if type(name) is not str or name in observed:
            raise PersonalPolicyError("check names must be unique strings")
        observed[name] = _integer(check["app_id"], "check App ID")
    expected = dict(context.required_check_apps)
    expected[context.governance_check] = app_id
    if observed != expected:
        raise PersonalPolicyError("required check producers mismatch")
    for key, enabled in (
        ("enforce_admins", True),
        ("allow_force_pushes", False),
        ("allow_deletions", False),
    ):
        record = _object(classic[key], {"enabled"}, key)
        if record["enabled"] is not enabled:
            raise PersonalPolicyError(f"{key} safeguard mismatch")


def _pages(value: object, repository_id: int, label: str) -> list[Any]:
    if type(value) is not list or not value:
        raise PersonalPolicyError(f"{label} pages must be nonempty")
    entries = []
    for index, item in enumerate(value, 1):
        page = _object(item, {"page", "repository_id", "ref", "entries", "next_page"}, label)
        _integer(page["page"], "page number")
        _integer(page["repository_id"], "page repository ID")
        if page["page"] != index or page["repository_id"] != repository_id or page["ref"] != _REF:
            raise PersonalPolicyError(f"{label} request binding mismatch")
        if index < len(value):
            _integer(page["next_page"], "next page number")
            if page["next_page"] != index + 1:
                raise PersonalPolicyError(f"{label} pagination is incomplete")
        elif page["next_page"] is not None:
            raise PersonalPolicyError(f"{label} pagination is unterminated")
        if type(page["entries"]) is not list:
            raise PersonalPolicyError(f"{label} entries must be an array")
        entries.extend(page["entries"])
    if len(entries) != 1:
        raise PersonalPolicyError(f"{label} must enumerate exactly one entry")
    return entries


def _rulesets(value: object, context: DeploymentProfile, app_id: int) -> None:
    rulesets = _object(value, {"enumeration", "details", "applicability"}, "rulesets")
    enumerated = _pages(
        rulesets["enumeration"], int(context.git_host_repository_id), "enumeration"
    )[0]
    enumeration = _object(enumerated, _ENUM_KEYS, "enumerated ruleset")
    _integer(enumeration["id"], "enumerated ruleset ID")
    details = rulesets["details"]
    if type(details) is not list or len(details) != 1:
        raise PersonalPolicyError("exactly one ruleset detail is required")
    detail = _object(
        details[0], _ENUM_KEYS | {"conditions", "rules", "bypass_actors"}, "ruleset detail"
    )
    ruleset_id = _integer(detail["id"], "ruleset ID")
    identity = {
        "id": ruleset_id,
        "source_type": "Repository",
        "source": f"{context.github_owner}/{context.github_repository}",
        "target": "branch",
        "enforcement": "active",
    }
    _equal(enumeration, identity, "enumeration identity")
    _equal({key: detail[key] for key in _ENUM_KEYS}, identity, "detail identity")
    _equal(
        detail["conditions"], {"ref_name": {"include": [_REF], "exclude": []}}, "ruleset conditions"
    )
    rule = {"type": "update", "parameters": {"update_allows_fetch_and_merge": False}}
    _equal(detail["rules"], [rule], "ruleset rules")
    _equal(
        detail["bypass_actors"],
        [{"actor_type": "Integration", "actor_id": app_id, "bypass_mode": "always"}],
        "ruleset bypass",
    )
    applicable = _pages(
        rulesets["applicability"], int(context.git_host_repository_id), "applicability"
    )[0]
    _object(
        applicable, {"ruleset_id", "source_type", "source", "type", "parameters"}, "applicable rule"
    )
    _integer(applicable["ruleset_id"], "applicable ruleset ID")
    _equal(
        applicable,
        {
            "ruleset_id": ruleset_id,
            "source_type": "Repository",
            "source": identity["source"],
            **rule,
        },
        "applicable rule projection",
    )


def verify_personal_snapshot(
    snapshot: Mapping[str, Any],
    *,
    context: DeploymentProfile,
    expected_integration_app_id: int,
    expected_policy_commit: str,
    expected_policy_blob_sha: str,
    expected_policy_hash: str,
    policy_json: bytes | str,
) -> PersonalStructuralProof:
    """Check already-parsed supplied structures, without authentication or I/O."""
    context_value = _context(context)
    app_id = _integer(expected_integration_app_id, "expected Integration App ID")
    commit = _sha(expected_policy_commit, "expected policy commit")
    blob = _sha(expected_policy_blob_sha, "expected policy blob")
    policy_hash = _sha(expected_policy_hash, "expected policy hash", 64)
    if not isinstance(snapshot, Mapping):
        raise PersonalPolicyError("snapshot must be a Mapping")
    value = _object(
        _clone_json(snapshot),
        {
            "schema_version",
            "repository",
            "integration_app",
            "initial",
            "final",
            "content",
            "policy",
        },
        "snapshot",
    )
    if value["schema_version"] != SNAPSHOT_VERSION:
        raise PersonalPolicyError("unsupported snapshot version")
    repository = _repository(value["repository"], context)
    _app(value["integration_app"], context, app_id)
    for phase in ("initial", "final"):
        observed = _object(value[phase], {"repository", "target", "protection"}, phase)
        _repository(observed["repository"], context)
        _equal(observed["repository"], repository, f"{phase} repository")
        target = _object(observed["target"], {"ref", "head", "protected"}, "target")
        _sha(target["head"], "target head")
        if target["ref"] != _REF or target["head"] != commit or target["protected"] is not True:
            raise PersonalPolicyError(f"{phase} target mismatch")
        protection = _object(observed["protection"], {"classic", "rulesets"}, "protection")
        _classic(protection["classic"], context, app_id)
        _rulesets(protection["rulesets"], context, app_id)
    _equal(value["initial"], value["final"], "initial/final observation")
    content = _object(value["content"], {"requested_ref", "requested_path", "blob_sha"}, "content")
    _equal(
        content,
        {"requested_ref": commit, "requested_path": context.policy_path, "blob_sha": blob},
        "content binding",
    )
    policy_record = _object(value["policy"], _POLICY_KEYS, "policy record")
    _equal(
        {key: policy_record[key] for key in _POLICY_KEYS - {"raw_json"}},
        {
            "commit": commit,
            "blob_sha": blob,
            "canonical_hash": policy_hash,
        },
        "policy identifiers",
    )
    raw_policy = _raw_bytes(policy_json)
    policy = parse_personal_json(raw_policy)
    if type(policy_record["raw_json"]) is not str:
        raise PersonalPolicyError("retained policy must be JSON text")
    retained = parse_personal_json(policy_record["raw_json"])
    if _raw_bytes(policy_record["raw_json"]) != raw_policy:
        raise PersonalPolicyError("raw policy bytes mismatch")
    if type(policy) is not dict or type(retained) is not dict:
        raise PersonalPolicyError("policy must be an object")
    try:
        validate_policy(policy)
    except ValidationError as exc:
        raise PersonalPolicyError("policy violates existing schema or semantics") from exc
    if (
        policy["project_id"] != context.project_id
        or policy["service_identity"] != context.service_identity
        or policy["repository"]
        != {
            "canonical_remote": context.canonical_remote,
            "git_host_repository_id": context.git_host_repository_id,
        }
        or policy["target_branches"] != [context.target_branch]
        or context.policy_path not in policy["protected_policy_paths"]
    ):
        raise PersonalPolicyError("policy authority domain or protected path mismatch")
    policy_bytes = canonical_personal_json(policy)
    if hashlib.sha256(policy_bytes).hexdigest() != policy_hash:
        raise PersonalPolicyError("recomputed policy hash mismatch")
    snapshot_bytes = canonical_personal_json(value)
    return PersonalStructuralProof(
        context_digest=hashlib.sha256(canonical_personal_json(context_value)).hexdigest(),
        snapshot_digest=hashlib.sha256(snapshot_bytes).hexdigest(),
        policy_commit=commit,
        policy_blob_sha=blob,
        policy_hash=policy_hash,
        snapshot_bytes=snapshot_bytes,
        policy_bytes=policy_bytes,
        raw_policy_bytes=raw_policy,
    )


def verify_personal_snapshot_json(
    raw_snapshot: bytes | str, **expectations: Any
) -> PersonalStructuralProof:
    """Raw snapshot facade with duplicate detection and pre-parse byte limit."""
    return verify_personal_snapshot(parse_personal_json(raw_snapshot), **expectations)


def _key(key: bytes) -> bytes:
    if type(key) is not bytes or len(key) < 32:
        raise PersonalPolicyError("fixture key must contain at least 32 bytes")
    return key


def _signature(payload: Mapping[str, Any], key: bytes) -> str:
    return hmac.new(
        _key(key), FIXTURE_DOMAIN + canonical_personal_json(payload), hashlib.sha256
    ).hexdigest()


def build_personal_fixture(
    key: bytes,
    *,
    snapshot_json: bytes | str,
    context: DeploymentProfile,
    expected_integration_app_id: int,
    expected_policy_commit: str,
    expected_policy_blob_sha: str,
    expected_policy_hash: str,
    policy_json: bytes | str,
    now: Callable[[], datetime],
    ttl_seconds: int = MAX_FIXTURE_TTL,
) -> bytes:
    """Sign only synthetic fixtures; clock runs after structural validation."""
    _key(key)
    _integer(ttl_seconds, "fixture TTL")
    if ttl_seconds > MAX_FIXTURE_TTL:
        raise PersonalPolicyError("fixture TTL exceeds 300 seconds")
    proof = verify_personal_snapshot_json(
        snapshot_json,
        context=context,
        expected_integration_app_id=expected_integration_app_id,
        expected_policy_commit=expected_policy_commit,
        expected_policy_blob_sha=expected_policy_blob_sha,
        expected_policy_hash=expected_policy_hash,
        policy_json=policy_json,
    )
    snapshot = parse_personal_json(proof.snapshot_bytes)
    timestamp = now()
    if (
        not isinstance(timestamp, datetime)
        or timestamp.tzinfo is None
        or timestamp.utcoffset() is None
    ):
        raise PersonalPolicyError("fixture producer clock must be timezone-aware")
    seconds = timestamp.timestamp()
    if not math.isfinite(seconds) or seconds < 0:
        raise PersonalPolicyError("fixture producer clock must be nonnegative")
    created_at = int(seconds)
    payload = {
        "schema_version": FIXTURE_VERSION,
        "provenance": "synthetic-fixture",
        "context": context.to_dict(),
        "context_digest": proof.context_digest,
        "selector": PERSONAL_SELECTOR,
        "integration_app": {
            "id": expected_integration_app_id,
            "slug": context.integration_app_slug,
        },
        "repository_owner": {"id": snapshot["repository"]["owner"]["id"], "type": "User"},
        "target": _REF,
        "snapshot": snapshot,
        "snapshot_digest": proof.snapshot_digest,
        "policy": snapshot["policy"],
        "created_at": created_at,
        "expires_at": created_at + ttl_seconds,
    }
    return canonical_personal_json({**payload, "signature": _signature(payload, key)})


def consume_personal_fixture(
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
    """Revalidate signed synthetic contents against independent expectations."""
    _key(key)
    envelope = _object(parse_personal_json(envelope_json), _ENVELOPE_KEYS, "fixture envelope")
    if (
        envelope["schema_version"] != FIXTURE_VERSION
        or envelope["provenance"] != "synthetic-fixture"
        or envelope["selector"] != PERSONAL_SELECTOR
        or envelope["target"] != _REF
    ):
        raise PersonalPolicyError("fixture domain, provenance or selector mismatch")
    expected_context = _context(context)
    # The outer raw parser already preserves nested duplicate-field rejection.
    signed_context = parse_personal_context(canonical_personal_json(envelope["context"]))
    _equal(signed_context.to_dict(), expected_context, "fixture context")
    _app(
        envelope["integration_app"],
        context,
        _integer(expected_integration_app_id, "expected App ID"),
    )
    proof = verify_personal_snapshot(
        envelope["snapshot"],
        context=context,
        expected_integration_app_id=expected_integration_app_id,
        expected_policy_commit=expected_policy_commit,
        expected_policy_blob_sha=expected_policy_blob_sha,
        expected_policy_hash=expected_policy_hash,
        policy_json=policy_json,
    )
    if (
        envelope["context_digest"] != proof.context_digest
        or envelope["snapshot_digest"] != proof.snapshot_digest
    ):
        raise PersonalPolicyError("recomputed fixture digest mismatch")
    owner = _object(envelope["repository_owner"], {"id", "type"}, "fixture owner")
    _integer(owner["id"], "fixture owner ID")
    _equal(
        owner,
        {"id": envelope["snapshot"]["repository"]["owner"]["id"], "type": "User"},
        "fixture owner",
    )
    _object(envelope["policy"], _POLICY_KEYS, "fixture policy")
    _equal(envelope["policy"], envelope["snapshot"]["policy"], "fixture policy")
    created = _integer(envelope["created_at"], "fixture creation epoch", minimum=0)
    expires = _integer(envelope["expires_at"], "fixture expiry epoch", minimum=0)
    if not 1 <= expires - created <= MAX_FIXTURE_TTL:
        raise PersonalPolicyError("fixture lifetime must be between 1 and 300 seconds")
    signature = _sha(envelope["signature"], "fixture signature", 64)
    payload = {key: value for key, value in envelope.items() if key != "signature"}
    if not hmac.compare_digest(signature, _signature(payload, key)):
        raise PersonalPolicyError("fixture signature mismatch")
    current = _integer(now(), "fixture consumer clock", minimum=0)
    if not created <= current < expires:
        raise PersonalPolicyError("fixture is future-dated or expired")
    return proof
