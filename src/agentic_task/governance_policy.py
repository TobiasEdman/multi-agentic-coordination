"""Repository-scoped autonomous-governance policy and activation checks."""

from __future__ import annotations

import json
import hashlib
import re
import subprocess
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping

from jsonschema import Draft202012Validator, ValidationError


POLICY_PATH = ".agents/agent-governance.json"

POLICY_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://multi-agentic.invalid/schemas/agent-governance-v1.json",
    "title": "agent-governance-policy-v1",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "project_id",
        "service_identity",
        "policy_version",
        "repository",
        "target_branches",
        "risk_tiers",
        "required_roles",
        "worker_attestation",
        "model_usage",
        "model_families",
        "protected_policy_paths",
    ],
    "properties": {
        "schema_version": {"const": "1.0"},
        "project_id": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
        },
        "service_identity": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$",
        },
        "policy_version": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
        },
        "repository": {
            "type": "object",
            "additionalProperties": False,
            "required": ["canonical_remote", "git_host_repository_id"],
            "properties": {
                "canonical_remote": {
                    "type": "string",
                    "pattern": r"^https://[^\s/]+/[^\s/]+/[^\s/]+(?:\.git)?$",
                },
                "git_host_repository_id": {"type": "string", "minLength": 1},
            },
        },
        "target_branches": {
            "type": "array",
            "minItems": 1,
            "uniqueItems": True,
            "items": {"type": "string", "minLength": 1},
        },
        "risk_tiers": {
            "type": "object",
            "additionalProperties": False,
            "required": ["ordinary", "security_governance"],
            "properties": {
                "ordinary": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["default", "required_checks"],
                    "properties": {
                        "default": {"const": True},
                        "required_checks": {
                            "type": "array",
                            "minItems": 1,
                            "uniqueItems": True,
                            "items": {"type": "string", "minLength": 1},
                        },
                    },
                },
                "security_governance": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["paths", "required_checks", "minimum_model_families"],
                    "properties": {
                        "paths": {
                            "type": "array",
                            "minItems": 1,
                            "uniqueItems": True,
                            "items": {"type": "string", "minLength": 1},
                        },
                        "required_checks": {
                            "type": "array",
                            "minItems": 1,
                            "uniqueItems": True,
                            "items": {"type": "string", "minLength": 1},
                        },
                        "minimum_model_families": {"type": "integer", "minimum": 2},
                    },
                },
            },
        },
        "required_roles": {
            "type": "object",
            "additionalProperties": False,
            "required": ["ordinary", "security_governance"],
            "properties": {
                "ordinary": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["correctness", "integration"],
                    "properties": {
                        "correctness": {"const": 1},
                        "integration": {"const": 1},
                    },
                },
                "security_governance": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["correctness", "security", "integration"],
                    "properties": {
                        "correctness": {"const": 1},
                        "security": {"const": 1},
                        "integration": {"const": 1},
                    },
                },
            },
        },
        "worker_attestation": {
            "type": "object",
            "additionalProperties": False,
            "required": ["producer_id", "image_digest", "command_sha256"],
            "properties": {
                "producer_id": {
                    "type": "string",
                    "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
                },
                "image_digest": {
                    "type": "string",
                    "pattern": r"^sha256:[0-9a-f]{64}$",
                },
                "command_sha256": {
                    "type": "string",
                    "pattern": r"^[0-9a-f]{64}$",
                },
            },
        },
        "model_usage": {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["profiles"],
                    "properties": {
                        "profiles": {
                            "type": "object",
                            "minProperties": 1,
                            "propertyNames": {"pattern": r"^[^\x00-\x20\x7f]{1,200}$"},
                            "additionalProperties": {"$ref": "#/$defs/modelUsageProfile"},
                        },
                    },
                },
            ]
        },
        "model_families": {
            "type": "object",
            "minProperties": 2,
            "propertyNames": {"pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"},
            "additionalProperties": {
                "type": "string",
                "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
            },
        },
        "protected_policy_paths": {
            "type": "array",
            "minItems": 1,
            "uniqueItems": True,
            "contains": {"const": POLICY_PATH},
            "items": {"type": "string", "minLength": 1},
        },
    },
    "$defs": {
        "modelUsageProfile": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "provider",
                "model",
                "per_call",
                "per_assignment",
                "cost_rates",
            ],
            "properties": {
                "provider": {"enum": ["openai", "anthropic"]},
                "model": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 200,
                    "pattern": r"^[^\x00-\x20\x7f]+$",
                },
                "per_call": {"$ref": "#/$defs/modelUsageLimit"},
                "per_assignment": {"$ref": "#/$defs/modelUsageLimit"},
                "cost_rates": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "input_microusd_per_million_tokens",
                        "output_microusd_per_million_tokens",
                    ],
                    "properties": {
                        "input_microusd_per_million_tokens": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 1_000_000_000_000,
                        },
                        "output_microusd_per_million_tokens": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 1_000_000_000_000,
                        },
                    },
                },
            },
        },
        "modelUsageLimit": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "max_input_tokens",
                "max_output_tokens",
                "max_total_tokens",
                "max_cost_microusd",
            ],
            "properties": {
                "max_input_tokens": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10_000_000,
                },
                "max_output_tokens": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10_000_000,
                },
                "max_total_tokens": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10_000_000,
                },
                "max_cost_microusd": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1_000_000_000_000,
                },
            },
        },
    },
}


class ActivationState(str, Enum):
    NO_POLICY = "no_policy"
    INVALID_POLICY = "invalid_policy"
    REGISTRATION_REQUIRED = "registration_required"
    REGISTRATION_MISMATCH = "registration_mismatch"
    ACTIVE = "active"


@dataclass(frozen=True)
class ActivationResult:
    state: ActivationState
    diagnostic: str
    policy: Mapping[str, Any] | None = None

    @property
    def active(self) -> bool:
        return self.state is ActivationState.ACTIVE


RegistrationLookup = Callable[[str], Mapping[str, Any] | None]


def normalize_remote(remote: str) -> str:
    """Normalize common GitHub SSH/HTTPS spellings without following redirects."""
    value = remote.strip().removesuffix(".git").rstrip("/")
    match = re.fullmatch(r"git@([^:]+):(.+)", value)
    if match:
        value = f"https://{match.group(1)}/{match.group(2)}"
    return value.lower()


def _validate_model_usage(value: object, model_families: Mapping[str, Any]) -> None:
    if value is None:
        raise ValidationError("policy model_usage is explicitly inactive")
    assert isinstance(value, Mapping)
    profiles = value["profiles"]
    assert isinstance(profiles, Mapping)
    if set(profiles) != set(model_families):
        raise ValidationError("model_usage profiles must exactly cover model_families")
    for model, profile in profiles.items():
        assert isinstance(profile, Mapping)
        if profile["model"] != model:
            raise ValidationError("model_usage profile key must equal its exact model")
        _validate_model_usage_profile(profile)


def _validate_model_usage_profile(value: Mapping[str, Any]) -> None:
    per_call = value["per_call"]
    per_assignment = value["per_assignment"]
    rates = value["cost_rates"]
    assert isinstance(per_call, Mapping)
    assert isinstance(per_assignment, Mapping)
    assert isinstance(rates, Mapping)
    for label, limits in (("per_call", per_call), ("per_assignment", per_assignment)):
        if limits["max_total_tokens"] > (limits["max_input_tokens"] + limits["max_output_tokens"]):
            raise ValidationError(f"model_usage {label} total exceeds input plus output")
    for field in (
        "max_input_tokens",
        "max_output_tokens",
        "max_total_tokens",
        "max_cost_microusd",
    ):
        if per_assignment[field] < per_call[field]:
            raise ValidationError(
                "model_usage assignment budget cannot fund one full provider call"
            )

    input_rate = rates["input_microusd_per_million_tokens"]
    output_rate = rates["output_microusd_per_million_tokens"]
    remaining = per_call["max_total_tokens"]
    if input_rate >= output_rate:
        input_tokens = min(per_call["max_input_tokens"], remaining)
        output_tokens = min(per_call["max_output_tokens"], remaining - input_tokens)
    else:
        output_tokens = min(per_call["max_output_tokens"], remaining)
        input_tokens = min(per_call["max_input_tokens"], remaining - output_tokens)
    numerator = input_tokens * input_rate + output_tokens * output_rate
    worst_case_cost = (numerator + 999_999) // 1_000_000
    if per_call["max_cost_microusd"] < worst_case_cost:
        raise ValidationError("model_usage per-call cost cannot cover its token ceilings")


def validate_policy(policy: Mapping[str, Any]) -> None:
    Draft202012Validator(POLICY_SCHEMA).validate(policy)
    model_families = policy["model_families"]
    assert isinstance(model_families, Mapping)
    if len(set(model_families.values())) < 2:
        raise ValidationError("policy requires at least two distinct model families")
    _validate_model_usage(policy["model_usage"], model_families)

    risk_tiers = policy["risk_tiers"]
    assert isinstance(risk_tiers, Mapping)
    ordinary = risk_tiers["ordinary"]
    high_risk = risk_tiers["security_governance"]
    assert isinstance(ordinary, Mapping) and isinstance(high_risk, Mapping)
    ordinary_checks = set(ordinary["required_checks"])
    if not ordinary_checks <= set(high_risk["required_checks"]):
        raise ValidationError("security/governance checks may not weaken ordinary checks")

    for field, values in (
        ("target_branches", policy["target_branches"]),
        ("protected_policy_paths", policy["protected_policy_paths"]),
        ("security_governance.paths", high_risk["paths"]),
        ("ordinary.required_checks", ordinary["required_checks"]),
        ("security_governance.required_checks", high_risk["required_checks"]),
    ):
        if any(
            not isinstance(value, str)
            or value != value.strip()
            or any(ord(character) < 32 for character in value)
            for value in values
        ):
            raise ValidationError(f"{field} contains a non-normalized value")


def policy_from_protected_branch(repo: Path, target_branch: str) -> Mapping[str, Any] | None:
    """Read policy from the protected branch, never from the working tree."""
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{target_branch}:{POLICY_PATH}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return json.loads(result.stdout)


def policy_content_hash(policy: Mapping[str, Any]) -> str:
    encoded = json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _git_value(repo: Path, *args: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def discover_activation(
    repo: Path,
    target_branch: str,
    registration_lookup: RegistrationLookup,
) -> ActivationResult:
    """Evaluate dual opt-in while remaining a strict no-op without policy.

    The registration callback is deliberately not called until a schema-valid
    policy has been found on the protected branch.  This makes globally
    installed discovery inert in unrelated repositories.
    """
    try:
        policy = policy_from_protected_branch(repo, target_branch)
    except (json.JSONDecodeError, OSError) as exc:
        return ActivationResult(ActivationState.INVALID_POLICY, str(exc))
    if policy is None:
        return ActivationResult(
            ActivationState.NO_POLICY,
            f"{POLICY_PATH} absent from protected branch {target_branch}; governance inactive",
        )
    try:
        validate_policy(policy)
    except Exception as exc:  # jsonschema exposes detailed, stable diagnostics
        return ActivationResult(ActivationState.INVALID_POLICY, str(exc), policy)

    local_remote = _git_value(repo, "remote", "get-url", "origin")
    policy_remote = normalize_remote(str(policy["repository"]["canonical_remote"]))
    if local_remote is None or normalize_remote(local_remote) != policy_remote:
        return ActivationResult(
            ActivationState.REGISTRATION_MISMATCH,
            "local origin does not match the protected policy repository identity",
            policy,
        )

    project_id = str(policy["project_id"])
    registration = registration_lookup(project_id)
    if registration is None:
        return ActivationResult(
            ActivationState.REGISTRATION_REQUIRED,
            f"project {project_id} is not registered; governance inactive",
            policy,
        )

    policy_commit = _git_value(repo, "rev-parse", target_branch)
    expected = {
        "project_id": project_id,
        "service_identity": policy["service_identity"],
        "canonical_remote": policy_remote,
        "target_branch": target_branch,
        "policy_version": policy["policy_version"],
        "policy_commit": policy_commit,
        "policy_hash": policy_content_hash(policy),
        "active": True,
    }
    actual = {
        "project_id": registration.get("project_id"),
        "service_identity": registration.get("service_identity"),
        "canonical_remote": normalize_remote(str(registration.get("canonical_remote", ""))),
        "target_branch": registration.get("target_branch"),
        "policy_version": registration.get("policy_version"),
        "policy_commit": registration.get(
            "policy_commit", registration.get("active_policy_commit")
        ),
        "policy_hash": registration.get("policy_hash", registration.get("active_policy_hash")),
        "active": registration.get("active", registration.get("enabled")) is True,
    }
    policy_host_id = policy["repository"].get("git_host_repository_id")
    registration_host_id = registration.get("git_host_repository_id")
    host_matches = policy_host_id is None or str(registration_host_id) == str(policy_host_id)
    if actual != expected or not host_matches or target_branch not in policy["target_branches"]:
        return ActivationResult(
            ActivationState.REGISTRATION_MISMATCH,
            "protected policy and service registration do not match",
            policy,
        )
    return ActivationResult(ActivationState.ACTIVE, "dual repository opt-in satisfied", policy)
