"""Synthetic C2 fixtures: structural consistency, never live API acceptance."""

from __future__ import annotations

import builtins
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import socket
import subprocess
from typing import Any

import pytest

from agentic_task.deployment_profile import DeploymentProfile, PILOT_BOOTSTRAP
from agentic_task.governance_policy import validate_policy
from agentic_task import personal_ruleset_policy as personal


KEY = b"synthetic-personal-fixture-key-32-bytes-minimum"
NOW = 1_790_000_000
COMMIT = "a" * 40
BLOB = "b" * 40
APP_ID = 733


def wire(value: object) -> bytes:
    """Independent test encoding, not the implementation canonicalizer."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()


def synthetic_context(
    owner: str = "SyntheticPerson", repository: str = "synthetic-business-app", repository_id: str = "9123"
) -> DeploymentProfile:
    return DeploymentProfile(
        organization_id="synthetic-domain",
        project_id=f"project-{repository}",
        canonical_remote=f"https://github.com/{owner}/{repository}.git",
        git_host_repository_id=repository_id,
        github_owner=owner,
        github_repository=repository,
        service_identity="github-app:synthetic-integration",
        target_branch="main",
        policy_path=".agents/agent-governance.json",
        integration_app_slug="synthetic-integration",
        governance_check="governance/quorum",
        isolated_verification_check="isolated-verification",
        required_check_apps={"lint": 15368, "unit": 15368},
        protection_selector="personal-update-ruleset-plus-classic-v1",
    )


def synthetic_policy(context: DeploymentProfile) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "project_id": context.project_id,
        "service_identity": context.service_identity,
        "policy_version": "synthetic-1",
        "repository": {
            "canonical_remote": context.canonical_remote,
            "git_host_repository_id": context.git_host_repository_id,
        },
        "target_branches": ["main"],
        "risk_tiers": {
            "ordinary": {"default": True, "required_checks": ["lint", "unit"]},
            "security_governance": {
                "paths": [".agents/**"],
                "required_checks": ["lint", "unit"],
                "minimum_model_families": 2,
            },
        },
        "required_roles": {
            "ordinary": {"correctness": 1, "integration": 1},
            "security_governance": {"correctness": 1, "security": 1, "integration": 1},
        },
        "worker_attestation": {
            "producer_id": "synthetic-runner",
            "image_digest": "sha256:" + "1" * 64,
            "command_sha256": "2" * 64,
        },
        "model_usage": {
            "profiles": {
                model: {
                    "provider": provider,
                    "model": model,
                    "per_call": {
                        "max_input_tokens": 1000,
                        "max_output_tokens": 500,
                        "max_total_tokens": 1500,
                        "max_cost_microusd": 10,
                    },
                    "per_assignment": {
                        "max_input_tokens": 3000,
                        "max_output_tokens": 1500,
                        "max_total_tokens": 4500,
                        "max_cost_microusd": 30,
                    },
                    "cost_rates": {
                        "input_microusd_per_million_tokens": 1000,
                        "output_microusd_per_million_tokens": 2000,
                    },
                }
                for model, provider in (("synthetic-a", "openai"), ("synthetic-b", "anthropic"))
            }
        },
        "model_families": {"synthetic-a": "family-a", "synthetic-b": "family-b"},
        "protected_policy_paths": list(
            dict.fromkeys([".agents/agent-governance.json", context.policy_path])
        ),
    }


def synthetic_snapshot(
    context: DeploymentProfile | None = None, app_id: int = APP_ID
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Reusable, explicitly synthetic valid fixture plus independent arguments."""
    context = context or synthetic_context()
    raw_policy = wire(synthetic_policy(context))
    policy_hash = hashlib.sha256(raw_policy).hexdigest()
    repository = {
        "id": int(context.git_host_repository_id),
        "full_name": f"{context.github_owner}/{context.github_repository}",
        "private": True,
        "default_branch": "main",
        "owner": {"id": 425, "login": context.github_owner, "type": "User"},
    }
    identity = {
        "id": 18,
        "source_type": "Repository",
        "source": repository["full_name"],
        "target": "branch",
        "enforcement": "active",
    }
    rule = {"type": "update", "parameters": {"update_allows_fetch_and_merge": False}}
    detail = {
        **identity,
        "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        "rules": [rule],
        "bypass_actors": [
            {"actor_type": "Integration", "actor_id": app_id, "bypass_mode": "always"}
        ],
    }

    def page(entries: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "page": 1,
            "repository_id": repository["id"],
            "ref": "refs/heads/main",
            "entries": entries,
            "next_page": None,
        }

    observation = {
        "repository": repository,
        "target": {"ref": "refs/heads/main", "head": COMMIT, "protected": True},
        "protection": {
            "classic": {
                "restrictions": None,
                "required_pull_request_reviews": None,
                "required_status_checks": {
                    "strict": True,
                    "contexts": [],
                    "checks": [
                        {"context": name, "app_id": producer}
                        for name, producer in {
                            **context.required_check_apps,
                            context.governance_check: app_id,
                        }.items()
                    ],
                },
                "enforce_admins": {"enabled": True},
                "allow_force_pushes": {"enabled": False},
                "allow_deletions": {"enabled": False},
            },
            "rulesets": {
                "enumeration": [page([identity])],
                "details": [detail],
                "applicability": [
                    page(
                        [
                            {
                                "ruleset_id": identity["id"],
                                "source_type": "Repository",
                                "source": repository["full_name"],
                                **rule,
                            }
                        ]
                    )
                ],
            },
        },
    }
    snapshot = {
        "schema_version": "personal-ruleset-snapshot-v1",
        "repository": deepcopy(repository),
        "integration_app": {"id": app_id, "slug": context.integration_app_slug},
        "initial": deepcopy(observation),
        "final": deepcopy(observation),
        "content": {
            "requested_ref": COMMIT,
            "requested_path": context.policy_path,
            "blob_sha": BLOB,
        },
        "policy": {
            "commit": COMMIT,
            "blob_sha": BLOB,
            "canonical_hash": policy_hash,
            "raw_json": raw_policy.decode(),
        },
    }
    arguments = {
        "context": context,
        "expected_integration_app_id": app_id,
        "expected_policy_commit": COMMIT,
        "expected_policy_blob_sha": BLOB,
        "expected_policy_hash": policy_hash,
        "policy_json": raw_policy,
    }
    return snapshot, arguments


def fixture_bundle(
    snapshot: dict[str, Any] | None = None, arguments: dict[str, Any] | None = None, **options: Any
) -> bytes:
    if snapshot is None:
        snapshot, arguments = synthetic_snapshot()
    assert arguments is not None
    return personal.build_personal_fixture(
        KEY,
        snapshot_json=wire(snapshot),
        **arguments,
        now=options.pop("now", lambda: datetime.fromtimestamp(NOW, timezone.utc)),
        **options,
    )


def resign(
    envelope: dict[str, Any],
    domain: bytes = b"multi-agentic-personal-policy-synthetic-fixture-v1\0",
) -> bytes:
    payload = {key: value for key, value in envelope.items() if key != "signature"}
    signature = hmac.new(KEY, domain + wire(payload), hashlib.sha256).hexdigest()
    return wire({**payload, "signature": signature})


def put(value: Any, path: tuple[Any, ...], replacement: Any) -> None:
    for key in path[:-1]:
        value = value[key]
    value[path[-1]] = replacement


def rewrite_policy(snapshot: dict[str, Any], args: dict[str, Any], change: Any) -> None:
    policy = json.loads(args["policy_json"])
    change(policy)
    raw = wire(policy)
    args.update(policy_json=raw, expected_policy_hash=hashlib.sha256(raw).hexdigest())
    snapshot["policy"].update(raw_json=raw.decode(), canonical_hash=args["expected_policy_hash"])


@pytest.mark.parametrize(
    "value,expected,digest",
    [
        (
            {"é": "e\u0301", "z": "é", "a": [1, 1.0, -0.0, True, None]},
            b'{"a":[1,1.0,-0.0,true,null],"z":"\\u00e9","\\u00e9":"e\\u0301"}',
            "5e218cb25e70fe398d2e2a3e3a0a204086c12fb5c545a1be895a40e7f71d16a7",
        ),
        (
            {"b": [2, 1], "a": 'line\n"\\'},
            b'{"a":"line\\n\\"\\\\","b":[2,1]}',
            "6d48f835a1240972ab36763b825bfa8bc5bc70ebd4f3fe6cdf3cc3033b25f5c4",
        ),
        ({}, b"{}", "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"),
    ],
)
def test_fixed_canonical_vectors(value: object, expected: bytes, digest: str) -> None:
    assert personal.canonical_personal_json(value) == expected
    assert hashlib.sha256(expected).hexdigest() == digest
    assert personal.canonical_personal_json(personal.parse_personal_json(expected)) == expected


def test_positive_raw_mapping_and_immutable_proof() -> None:
    snapshot, arguments = synthetic_snapshot()
    proof = personal.verify_personal_snapshot(snapshot, **arguments)
    assert personal.verify_personal_snapshot_json(wire(snapshot), **arguments) == proof
    assert proof.snapshot_digest == hashlib.sha256(wire(snapshot)).hexdigest()
    assert proof.context_digest == arguments["context"].digest
    assert proof.policy_bytes == arguments["policy_json"]
    assert set(proof.__dataclass_fields__) == {
        "context_digest",
        "snapshot_digest",
        "policy_commit",
        "policy_blob_sha",
        "policy_hash",
        "snapshot_bytes",
        "policy_bytes",
        "raw_policy_bytes",
    }
    snapshot["repository"]["owner"]["id"] = 999
    assert json.loads(proof.snapshot_bytes)["repository"]["owner"]["id"] == 425
    with pytest.raises(FrozenInstanceError):
        proof.policy_hash = "f" * 64
    with pytest.raises(TypeError):
        proof.snapshot_bytes[0] = 0


def test_positive_wrappers_use_same_core_and_never_claim_live_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentic_task.policy_verifier import build_personal_fixture_bundle
    from agentic_task.pilot_service import consume_personal_fixture_bundle

    snapshot, arguments = synthetic_snapshot()
    calls = []
    original = personal.verify_personal_snapshot

    def record(*args: Any, **kwargs: Any) -> personal.PersonalStructuralProof:
        calls.append("core")
        return original(*args, **kwargs)

    monkeypatch.setattr(personal, "verify_personal_snapshot", record)
    raw = build_personal_fixture_bundle(
        KEY,
        snapshot_json=wire(snapshot),
        **arguments,
        now=lambda: datetime.fromtimestamp(NOW, timezone.utc),
    )
    proof = consume_personal_fixture_bundle(raw, KEY, **arguments, now=lambda: NOW)
    assert calls == ["core", "core"]
    assert proof == original(snapshot, **arguments)
    envelope = json.loads(raw)
    assert envelope["provenance"] == "synthetic-fixture"
    assert envelope["schema_version"] == "personal-policy-synthetic-fixture-v1"
    assert envelope["created_at"] == NOW and envelope["expires_at"] == NOW + 300
    assert "active" not in envelope and "verified_at" not in envelope


def test_interleaved_contexts_and_no_name_or_id_prefix_gate() -> None:
    # Both cases are synthetic, even though the second uses ordinary-looking names.
    first = synthetic_snapshot()
    second_context = replace(
        synthetic_context("Pat", "project", "1"),
        integration_app_slug="integration",
        service_identity="github-app:integration",
    )
    second = synthetic_snapshot(second_context, 1)
    proofs = []
    for snapshot, arguments in [first, second, first]:
        raw = fixture_bundle(snapshot, arguments)
        proofs.append(personal.consume_personal_fixture(raw, KEY, **arguments, now=lambda: NOW))
    assert proofs[0] == proofs[2]
    assert proofs[0].context_digest != proofs[1].context_digest


@pytest.mark.parametrize(
    "raw", [b'{"a":1,"a":2}', b'{"a":{"b":1,"b":2}}', b'[{"x":1,"x":1}]', b'{"a":1,"\\u0061":2}']
)
def test_reject_raw_duplicate_keys(raw: bytes) -> None:
    with pytest.raises(personal.PersonalPolicyError, match="duplicate"):
        personal.parse_personal_json(raw)


@pytest.mark.parametrize(
    "raw",
    [
        b"NaN",
        b"Infinity",
        b"-Infinity",
        b"1e999",
        b'"\xff"',
        '"\ud800"',
        b'"\\udfff"',
        b'{"\\ud800":0}',
        b"{} trailing",
    ],
)
def test_reject_nonfinite_unicode_and_invalid_json(raw: bytes | str) -> None:
    with pytest.raises(personal.PersonalPolicyError):
        personal.parse_personal_json(raw)


def test_raw_byte_limit_before_json_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    boundary = b'"' + b"x" * (1_048_576 - 2) + b'"'
    assert len(personal.parse_personal_json(boundary)) == 1_048_574
    # Valid multibyte input is bounded by encoded bytes, not character count.
    assert personal.parse_personal_json('"' + "é" * 524287 + '"') == "é" * 524287
    monkeypatch.setattr(
        personal.json, "loads", lambda *_a, **_kw: pytest.fail("oversize JSON parsed")
    )
    for raw in (boundary + b" ", '"' + "é" * 524288 + '"'):
        with pytest.raises(personal.PersonalPolicyError, match="byte limit"):
            personal.parse_personal_json(raw)


def test_depth_and_total_member_element_boundaries() -> None:
    assert personal.parse_personal_json("[" * 32 + "0" + "]" * 32)
    with pytest.raises(personal.PersonalPolicyError, match="depth"):
        personal.parse_personal_json("[" * 33 + "0" + "]" * 33)
    assert personal.parse_personal_json(json.dumps({"array": [0] * 9999}))
    with pytest.raises(personal.PersonalPolicyError, match="member and element"):
        personal.parse_personal_json(json.dumps({"array": [0] * 10000}))
    assert len(personal.parse_personal_json(json.dumps({str(i): 0 for i in range(10000)}))) == 10000
    with pytest.raises(personal.PersonalPolicyError, match="member and element"):
        personal.parse_personal_json(json.dumps({str(i): 0 for i in range(10001)}))
    # Braces and escaped quotes inside strings must not count as containers.
    assert personal.parse_personal_json(json.dumps('"\\' + "[" * 100)) == '"\\' + "[" * 100


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        {1: "bad"},
        {"x": (1, 2)},
        b"{}",
        {"x": "\ud800"},
        {"\ud800": "x"},
        object(),
    ],
)
def test_mapping_and_canonical_values_are_strict(value: object) -> None:
    with pytest.raises(personal.PersonalPolicyError):
        personal.canonical_personal_json(value)


def test_mapping_cycle_alias_depth_and_size_boundaries() -> None:
    cycle: dict[str, Any] = {}
    cycle["self"] = cycle
    with pytest.raises(personal.PersonalPolicyError, match="cycle"):
        personal.canonical_personal_json(cycle)
    same = {"x": 1}
    assert personal.canonical_personal_json([same, same]) == b'[{"x":1},{"x":1}]'
    nested: Any = 0
    for _ in range(32):
        nested = [nested]
    assert personal.canonical_personal_json(nested)
    with pytest.raises(personal.PersonalPolicyError, match="depth"):
        personal.canonical_personal_json([nested])
    with pytest.raises(personal.PersonalPolicyError, match="byte limit"):
        personal.canonical_personal_json("x" * 1_048_575)
    with pytest.raises(personal.PersonalPolicyError, match="member and element"):
        personal.canonical_personal_json([0] * 10001)


def test_raw_context_boundary_and_explicit_context_requirement() -> None:
    context = synthetic_context()
    assert personal.parse_personal_context(wire(context.to_dict())) == context
    duplicate = wire(context.to_dict())[:-1] + b',"project_id":"other"}'
    with pytest.raises(personal.PersonalPolicyError, match="duplicate"):
        personal.parse_personal_context(duplicate)
    snapshot, args = synthetic_snapshot()
    for bad_context in (
        None,
        context.to_dict(),
        PILOT_BOOTSTRAP,
        replace(context, target_branch="other"),
    ):
        with pytest.raises(personal.PersonalPolicyError):
            personal.verify_personal_snapshot(snapshot, **{**args, "context": bad_context})
    with pytest.raises(personal.PersonalPolicyError):
        personal.parse_personal_context(wire({**context.to_dict(), "extra": True}))


# Each path is changed independently. The unchanged second observation also
# catches disagreements; later tests change both observations to isolate guards.
SNAPSHOT_MUTATIONS = [
    (("schema_version",), "unknown"),
    (("repository", "id"), 2),
    (("repository", "id"), True),
    (("repository", "id"), 9123.0),
    (("repository", "owner", "id"), False),
    (("repository", "owner", "type"), "Organization"),
    (("repository", "owner", "login"), "Other"),
    (("repository", "full_name"), "Other/project"),
    (("repository", "private"), False),
    (("repository", "default_branch"), "dev"),
    (("integration_app", "id"), 734),
    (("integration_app", "slug"), "other"),
    (("initial", "repository", "owner", "id"), 999),
    (("final", "repository", "owner", "id"), 999),
    (("initial", "target", "head"), "c" * 40),
    (("final", "target", "head"), "c" * 40),
    (("initial", "target", "protected"), False),
    (("final", "target", "ref"), "refs/heads/dev"),
    (("content", "requested_ref"), "c" * 40),
    (("content", "requested_path"), ".agents/other.json"),
    (("content", "blob_sha"), "c" * 40),
    (("policy", "commit"), "c" * 40),
    (("policy", "blob_sha"), "c" * 40),
    (("policy", "canonical_hash"), "c" * 64),
    (("policy", "raw_json"), "{}"),
]


@pytest.mark.parametrize("path,replacement", SNAPSHOT_MUTATIONS)
def test_independent_snapshot_bindings(path: tuple[Any, ...], replacement: Any) -> None:
    snapshot, args = synthetic_snapshot()
    put(snapshot, path, replacement)
    with pytest.raises(personal.PersonalPolicyError):
        personal.verify_personal_snapshot(snapshot, **args)


PROTECTION_MUTATIONS = [
    (("classic", "restrictions"), {}),
    (("classic", "required_pull_request_reviews"), {}),
    (("classic", "required_status_checks", "strict"), False),
    (("classic", "required_status_checks", "contexts"), ["lint"]),
    (("classic", "required_status_checks", "checks", 0, "app_id"), -1),
    (("classic", "required_status_checks", "checks", 0, "app_id"), 99),
    (("classic", "required_status_checks", "checks", 0, "app_id"), True),
    (("classic", "required_status_checks", "checks", 0, "context"), "other"),
    (("classic", "required_status_checks", "checks", 1, "context"), "lint"),
    (("classic", "required_status_checks", "checks"), []),
    (("classic", "enforce_admins", "enabled"), False),
    (("classic", "allow_force_pushes", "enabled"), True),
    (("classic", "allow_deletions", "enabled"), True),
    (("rulesets", "enumeration"), []),
    (("rulesets", "details"), []),
    (("rulesets", "applicability"), []),
    (("rulesets", "enumeration", 0, "entries"), []),
    (("rulesets", "enumeration", 0, "next_page"), 2),
    (("rulesets", "enumeration", 0, "page"), 2),
    (("rulesets", "enumeration", 0, "page"), True),
    (("rulesets", "enumeration", 0, "repository_id"), 99),
    (("rulesets", "enumeration", 0, "ref"), "refs/heads/dev"),
    (("rulesets", "enumeration", 0, "entries", 0, "id"), 99),
    (("rulesets", "details", 0, "conditions", "ref_name", "include"), ["~DEFAULT_BRANCH"]),
    (("rulesets", "details", 0, "conditions", "ref_name", "include"), ["refs/heads/*"]),
    (("rulesets", "details", 0, "conditions", "ref_name", "exclude"), ["refs/heads/main"]),
    (("rulesets", "details", 0, "rules", 0, "parameters", "update_allows_fetch_and_merge"), True),
    (("rulesets", "details", 0, "rules", 0, "parameters", "update_allows_fetch_and_merge"), 0),
    (("rulesets", "details", 0, "rules", 0, "type"), "required_status_checks"),
    (("rulesets", "details", 0, "bypass_actors"), []),
    (("rulesets", "details", 0, "bypass_actors", 0, "actor_id"), 99),
    (("rulesets", "details", 0, "bypass_actors", 0, "actor_id"), 733.0),
    (("rulesets", "details", 0, "bypass_actors", 0, "actor_type"), "Team"),
    (("rulesets", "details", 0, "bypass_actors", 0, "bypass_mode"), "pull_request"),
    (("rulesets", "applicability", 0, "entries", 0, "ruleset_id"), 99),
    (("rulesets", "applicability", 0, "entries", 0, "source_type"), "Organization"),
    (("rulesets", "applicability", 0, "entries", 0, "source"), "Other/repo"),
    (("rulesets", "applicability", 0, "entries", 0, "parameters"), {}),
    (("rulesets", "applicability", 0, "next_page"), 2),
]


@pytest.mark.parametrize("path,replacement", PROTECTION_MUTATIONS)
def test_guard_mutations_with_equal_initial_and_final(
    path: tuple[Any, ...], replacement: Any
) -> None:
    snapshot, args = synthetic_snapshot()
    for phase in ("initial", "final"):
        put(snapshot[phase]["protection"], path, deepcopy(replacement))
    with pytest.raises(personal.PersonalPolicyError):
        personal.verify_personal_snapshot(snapshot, **args)


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_type", "Organization"),
        ("source_type", "Unknown"),
        ("source", "Other/repo"),
        ("target", "tag"),
        ("enforcement", "disabled"),
        ("enforcement", "evaluate"),
        ("id", True),
        ("id", 18.0),
    ],
)
def test_consistent_enumeration_and_detail_cannot_widen_scope(field: str, value: object) -> None:
    snapshot, args = synthetic_snapshot()
    for phase in ("initial", "final"):
        rules = snapshot[phase]["protection"]["rulesets"]
        rules["enumeration"][0]["entries"][0][field] = value
        rules["details"][0][field] = value
    with pytest.raises(personal.PersonalPolicyError):
        personal.verify_personal_snapshot(snapshot, **args)


@pytest.mark.parametrize(
    "path",
    [
        ("enumeration", 0, "entries"),
        ("details",),
        ("applicability", 0, "entries"),
        ("details", 0, "rules"),
        ("details", 0, "bypass_actors"),
    ],
)
def test_additional_ruleset_rule_actor_or_projection_refused(path: tuple[Any, ...]) -> None:
    snapshot, args = synthetic_snapshot()
    for phase in ("initial", "final"):
        current = snapshot[phase]["protection"]["rulesets"]
        for key in path:
            current = current[key]
        current.append(deepcopy(current[0]))
    with pytest.raises(personal.PersonalPolicyError):
        personal.verify_personal_snapshot(snapshot, **args)


def test_complete_pagination_and_independent_transcript_disagreement() -> None:
    snapshot, args = synthetic_snapshot()
    for phase in ("initial", "final"):
        for name in ("enumeration", "applicability"):
            pages = snapshot[phase]["protection"]["rulesets"][name]
            pages[0]["next_page"] = 2
            pages.append({**deepcopy(pages[0]), "page": 2, "next_page": None, "entries": []})
    personal.verify_personal_snapshot(snapshot, **args)
    inconsistent = deepcopy(snapshot)
    inconsistent["final"]["protection"]["rulesets"]["enumeration"][0]["next_page"] = True
    with pytest.raises(personal.PersonalPolicyError):
        personal.verify_personal_snapshot(inconsistent, **args)
    inconsistent = deepcopy(snapshot)
    # Both transcripts are independently valid but not the same full observation.
    for name in ("enumeration", "applicability"):
        pages = inconsistent["final"]["protection"]["rulesets"][name]
        pages[:] = [{**pages[0], "next_page": None}]
    with pytest.raises(personal.PersonalPolicyError, match="initial/final"):
        personal.verify_personal_snapshot(inconsistent, **args)


def all_object_paths(value: object, prefix: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    result = []
    if isinstance(value, dict):
        result.append(prefix)
        for key, child in value.items():
            result.extend(all_object_paths(child, (*prefix, key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            result.extend(all_object_paths(child, (*prefix, index)))
    return result


def test_every_snapshot_object_rejects_unknown_and_missing_fields() -> None:
    snapshot, args = synthetic_snapshot()
    for path in all_object_paths(snapshot):
        for mode in ("unknown", "missing"):
            changed = deepcopy(snapshot)
            item = changed
            for key in path:
                item = item[key]
            if mode == "unknown":
                item["unsupported"] = True
            else:
                del item[next(iter(item))]
            with pytest.raises(personal.PersonalPolicyError):
                personal.verify_personal_snapshot(changed, **args)


@pytest.mark.parametrize(
    "name,value",
    [
        ("expected_integration_app_id", True),
        ("expected_integration_app_id", 733.0),
        ("expected_integration_app_id", 0),
        ("expected_integration_app_id", 734),
        ("expected_policy_commit", "c" * 40),
        ("expected_policy_blob_sha", "c" * 40),
        ("expected_policy_hash", "c" * 64),
        ("expected_policy_commit", "A" * 40),
        ("policy_json", b"{}"),
    ],
)
def test_expected_bindings_are_independent(name: str, value: object) -> None:
    snapshot, args = synthetic_snapshot()
    args[name] = value
    with pytest.raises(personal.PersonalPolicyError):
        personal.verify_personal_snapshot(snapshot, **args)


@pytest.mark.parametrize(
    "path,value",
    [
        (("project_id",), "other"),
        (("service_identity",), "github-app:other"),
        (("repository", "canonical_remote"), "https://github.com/Other/repo.git"),
        (("repository", "git_host_repository_id"), "99"),
        (("target_branches",), ["main", "dev"]),
        (("target_branches",), ["dev"]),
        (("protected_policy_paths",), []),
        (("required_roles", "ordinary", "integration"), 2),
    ],
)
def test_policy_semantic_and_binding_refusals_with_correct_hash(
    path: tuple[Any, ...], value: object
) -> None:
    snapshot, args = synthetic_snapshot()
    rewrite_policy(snapshot, args, lambda policy: put(policy, path, value))
    with pytest.raises(personal.PersonalPolicyError):
        personal.verify_personal_snapshot(snapshot, **args)


def test_custom_policy_path_and_existing_numeric_semantics() -> None:
    context = replace(synthetic_context(), policy_path=".agents/personal-policy.json")
    snapshot, args = synthetic_snapshot(context)
    rewrite_policy(
        snapshot,
        args,
        lambda policy: put(
            policy, ("risk_tiers", "security_governance", "minimum_model_families"), 2.0
        ),
    )
    validate_policy(json.loads(args["policy_json"]))
    personal.verify_personal_snapshot(snapshot, **args)
    rewrite_policy(
        snapshot, args, lambda policy: policy["protected_policy_paths"].remove(context.policy_path)
    )
    with pytest.raises(personal.PersonalPolicyError, match="protected path"):
        personal.verify_personal_snapshot(snapshot, **args)


def test_raw_policy_spelling_is_bound_and_nested_duplicate_keys_are_rejected() -> None:
    snapshot, args = synthetic_snapshot()
    pretty = json.dumps(json.loads(args["policy_json"]), indent=2).encode()
    snapshot["policy"]["raw_json"] = pretty.decode()
    args["policy_json"] = pretty
    proof = personal.verify_personal_snapshot(snapshot, **args)
    assert proof.raw_policy_bytes == pretty and proof.policy_bytes != pretty
    assert proof.policy_hash == hashlib.sha256(proof.policy_bytes).hexdigest()
    args["policy_json"] = proof.policy_bytes
    with pytest.raises(personal.PersonalPolicyError, match="bytes mismatch"):
        personal.verify_personal_snapshot(snapshot, **args)
    duplicate = proof.policy_bytes[:-1] + b',"policy_version":"duplicate"}'
    args["policy_json"] = duplicate
    snapshot["policy"]["raw_json"] = duplicate.decode()
    with pytest.raises(personal.PersonalPolicyError, match="duplicate"):
        personal.verify_personal_snapshot(snapshot, **args)


def test_snapshot_raw_boundary_and_mapping_discarded_duplicates_are_distinct() -> None:
    snapshot, args = synthetic_snapshot()
    raw = wire(snapshot)[:-1] + b',"schema_version":"personal-ruleset-snapshot-v1"}'
    with pytest.raises(personal.PersonalPolicyError, match="duplicate"):
        personal.verify_personal_snapshot_json(raw, **args)
    # The documented already-parsed path cannot recover a caller parser's loss.
    personal.verify_personal_snapshot(json.loads(raw), **args)
    for mapping in (snapshot, {"fake": True}):
        with pytest.raises(personal.PersonalPolicyError, match="raw JSON"):
            personal.build_personal_fixture(
                KEY, snapshot_json=mapping, **args, now=lambda: pytest.fail("clock")
            )


ENVELOPE_MUTATIONS = [
    (("schema_version",), "1.0"),
    (("provenance",), "authenticated-github-api"),
    (("selector",), "github-classic-organization-v1"),
    (("target",), "refs/heads/dev"),
    (("context_digest",), "f" * 64),
    (("snapshot_digest",), "f" * 64),
    (("integration_app", "id"), 734),
    (("integration_app", "slug"), "other"),
    (("repository_owner", "id"), 426),
    (("repository_owner", "type"), "Organization"),
    (("policy", "commit"), "f" * 40),
    (("policy", "blob_sha"), "f" * 40),
    (("policy", "canonical_hash"), "f" * 64),
    (("policy", "raw_json"), "{}"),
    (("context", "project_id"), "other"),
    (("created_at",), True),
    (("created_at",), float(NOW)),
    (("expires_at",), float(NOW + 300)),
    (("expires_at",), False),
    (("created_at",), -1),
    (("expires_at",), NOW),
    (("expires_at",), NOW + 301),
]


@pytest.mark.parametrize("path,replacement", ENVELOPE_MUTATIONS)
def test_resigned_envelope_cannot_override_independent_bindings(
    path: tuple[Any, ...], replacement: object
) -> None:
    _, args = synthetic_snapshot()
    envelope = json.loads(fixture_bundle())
    put(envelope, path, replacement)
    with pytest.raises(personal.PersonalPolicyError):
        personal.consume_personal_fixture(resign(envelope), KEY, **args, now=lambda: NOW)


def test_consumer_revalidates_core_after_resigning_full_snapshot() -> None:
    _, args = synthetic_snapshot()
    envelope = json.loads(fixture_bundle())
    for phase in ("initial", "final"):
        envelope["snapshot"][phase]["protection"]["classic"]["allow_force_pushes"]["enabled"] = True
    envelope["snapshot_digest"] = hashlib.sha256(wire(envelope["snapshot"])).hexdigest()
    with pytest.raises(personal.PersonalPolicyError, match="allow_force_pushes"):
        personal.consume_personal_fixture(
            resign(envelope), KEY, **args, now=lambda: pytest.fail("clock before structure")
        )


def test_fully_resigned_cross_context_and_app_substitution() -> None:
    _, expected = synthetic_snapshot()
    other_snapshot, other = synthetic_snapshot(
        synthetic_context("AnotherPerson", "another", "8123"), 1733
    )
    signed = fixture_bundle(other_snapshot, other)
    with pytest.raises(personal.PersonalPolicyError, match="context"):
        personal.consume_personal_fixture(signed, KEY, **expected, now=lambda: NOW)
    same_context_snapshot, other_app = synthetic_snapshot(app_id=1733)
    signed = fixture_bundle(same_context_snapshot, other_app)
    with pytest.raises(personal.PersonalPolicyError, match="App"):
        personal.consume_personal_fixture(signed, KEY, **expected, now=lambda: NOW)


@pytest.mark.parametrize(
    "domain",
    [
        b"",
        b"multi-agentic-policy-evidence-v1\0",
        b"multi-agentic-personal-policy-synthetic-fixture-v1",
        b"multi-agentic-personal-policy-synthetic-fixture-v2\0",
    ],
)
def test_hmac_domain_separation(domain: bytes) -> None:
    _, args = synthetic_snapshot()
    with pytest.raises(personal.PersonalPolicyError, match="signature"):
        personal.consume_personal_fixture(
            resign(json.loads(fixture_bundle()), domain), KEY, **args, now=lambda: NOW
        )


def test_signature_tamper_unknown_fields_and_duplicate_envelope_context() -> None:
    _, args = synthetic_snapshot()
    raw = fixture_bundle()
    envelope = json.loads(raw)
    envelope["signature"] = "0" * 64
    with pytest.raises(personal.PersonalPolicyError, match="signature"):
        personal.consume_personal_fixture(wire(envelope), KEY, **args, now=lambda: NOW)
    envelope = json.loads(raw)
    envelope["complete"] = True
    with pytest.raises(personal.PersonalPolicyError, match="unknown"):
        personal.consume_personal_fixture(resign(envelope), KEY, **args, now=lambda: NOW)
    for duplicate in (
        raw[:-1] + b',"provenance":"synthetic-fixture"}',
        raw.replace(b'"context":{', b'"context":{"project_id":"discarded",', 1),
    ):
        with pytest.raises(personal.PersonalPolicyError, match="duplicate"):
            personal.consume_personal_fixture(duplicate, KEY, **args, now=lambda: NOW)
    with pytest.raises(personal.PersonalPolicyError, match="raw JSON"):
        personal.consume_personal_fixture(json.loads(raw), KEY, **args, now=lambda: NOW)


@pytest.mark.parametrize("ttl", [0, -1, 301, True, 1.0, "300"])
def test_invalid_fixture_ttl(ttl: object) -> None:
    with pytest.raises(personal.PersonalPolicyError):
        fixture_bundle(ttl_seconds=ttl)


@pytest.mark.parametrize("ttl", [1, 300])
def test_lifetime_replay_and_expiry_boundaries(ttl: int) -> None:
    _, args = synthetic_snapshot()
    raw = fixture_bundle(ttl_seconds=ttl)
    expected = personal.consume_personal_fixture(raw, KEY, **args, now=lambda: NOW)
    # Stateless repeated use is allowed only inside the fixture window.
    assert (
        personal.consume_personal_fixture(raw, KEY, **args, now=lambda: NOW + ttl - 1) == expected
    )
    for epoch in (NOW - 1, NOW + ttl, NOW + ttl + 1, True, float(NOW), -1):
        with pytest.raises(personal.PersonalPolicyError):
            personal.consume_personal_fixture(raw, KEY, **args, now=lambda: epoch)


@pytest.mark.parametrize(
    "timestamp",
    [
        datetime(2026, 1, 1),
        datetime(1969, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc),
        NOW,
        None,
    ],
)
def test_producer_clock_requires_aware_nonnegative_datetime(timestamp: object) -> None:
    with pytest.raises(personal.PersonalPolicyError):
        fixture_bundle(now=lambda: timestamp)


@pytest.mark.parametrize("key", [b"x" * 31, "x" * 32, bytearray(b"x" * 32), b""])
def test_fixture_key_boundaries(key: object) -> None:
    snapshot, args = synthetic_snapshot()
    with pytest.raises(personal.PersonalPolicyError, match="key"):
        personal.build_personal_fixture(
            key, snapshot_json=wire(snapshot), **args, now=lambda: pytest.fail("clock")
        )
    with pytest.raises(personal.PersonalPolicyError, match="key"):
        personal.consume_personal_fixture(
            fixture_bundle(), key, **args, now=lambda: pytest.fail("clock")
        )


def test_clocks_after_validation_and_new_envelope_does_not_assert_observation_age() -> None:
    snapshot, args = synthetic_snapshot()
    snapshot["content"]["requested_ref"] = "c" * 40
    with pytest.raises(personal.PersonalPolicyError):
        fixture_bundle(
            snapshot, args, now=lambda: pytest.fail("clock before structural validation")
        )
    snapshot, args = synthetic_snapshot()
    old = fixture_bundle(snapshot, args)
    future = NOW + 10_000
    refreshed = fixture_bundle(
        snapshot, args, now=lambda: datetime.fromtimestamp(future, timezone.utc)
    )
    proof = personal.consume_personal_fixture(refreshed, KEY, **args, now=lambda: future)
    assert json.loads(old)["snapshot"] == json.loads(refreshed)["snapshot"]
    assert proof.snapshot_digest == json.loads(old)["snapshot_digest"]
    with pytest.raises(personal.PersonalPolicyError):
        personal.consume_personal_fixture(old, KEY, **args, now=lambda: future)


def test_pure_core_and_helpers_perform_no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot, args = synthetic_snapshot()

    # Imports and all fixture setup occur before installing effect tripwires.
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("pure personal-policy helper performed I/O")

    with monkeypatch.context() as scoped:
        for module, name in (
            (builtins, "open"),
            (Path, "open"),
            (os, "open"),
            (os, "getenv"),
            (socket, "socket"),
            (subprocess, "Popen"),
        ):
            scoped.setattr(module, name, forbidden)
        proof = personal.verify_personal_snapshot(snapshot, **args)
        raw = fixture_bundle(snapshot, args)
        assert personal.consume_personal_fixture(raw, KEY, **args, now=lambda: NOW) == proof


def test_both_observed_heads_cannot_replace_expected_policy_commit() -> None:
    snapshot, args = synthetic_snapshot()
    for phase in ("initial", "final"):
        snapshot[phase]["target"]["head"] = "c" * 40
    with pytest.raises(personal.PersonalPolicyError, match="target mismatch"):
        personal.verify_personal_snapshot(snapshot, **args)


def test_policy_hash_is_recomputed_even_when_both_asserted_hashes_agree() -> None:
    snapshot, args = synthetic_snapshot()
    policy = json.loads(args["policy_json"])
    policy["policy_version"] = "synthetic-replacement"
    args["policy_json"] = wire(policy)
    snapshot["policy"]["raw_json"] = args["policy_json"].decode()
    with pytest.raises(personal.PersonalPolicyError, match="recomputed policy hash"):
        personal.verify_personal_snapshot(snapshot, **args)


def test_policy_b_under_stable_head_a_cannot_change_content_ref() -> None:
    snapshot, args = synthetic_snapshot()
    rewrite_policy(snapshot, args, lambda policy: policy.update(policy_version="synthetic-b"))
    snapshot["policy"]["commit"] = "c" * 40
    snapshot["content"]["requested_ref"] = "c" * 40
    with pytest.raises(personal.PersonalPolicyError, match="content binding"):
        personal.verify_personal_snapshot(snapshot, **args)


def test_strict_boolean_ids_not_hidden_by_other_mismatches() -> None:
    snapshot, args = synthetic_snapshot(app_id=1)
    snapshot["integration_app"]["id"] = True
    with pytest.raises(personal.PersonalPolicyError, match="strict integer"):
        personal.verify_personal_snapshot(snapshot, **args)
    snapshot, args = synthetic_snapshot()
    for repository in (
        snapshot["repository"],
        snapshot["initial"]["repository"],
        snapshot["final"]["repository"],
    ):
        repository["owner"]["id"] = True
    with pytest.raises(personal.PersonalPolicyError, match="strict integer"):
        personal.verify_personal_snapshot(snapshot, **args)


def test_strict_boolean_epoch_inside_otherwise_valid_window() -> None:
    snapshot, args = synthetic_snapshot()
    envelope = json.loads(
        fixture_bundle(snapshot, args, now=lambda: datetime.fromtimestamp(0, timezone.utc))
    )
    with pytest.raises(personal.PersonalPolicyError, match="strict integer"):
        personal.consume_personal_fixture(wire(envelope), KEY, **args, now=lambda: True)
    envelope["created_at"] = False
    with pytest.raises(personal.PersonalPolicyError, match="strict integer"):
        personal.consume_personal_fixture(resign(envelope), KEY, **args, now=lambda: 1)


@pytest.mark.parametrize("boundary", ["context", "snapshot", "policy", "envelope"])
def test_each_raw_api_rejects_oversized_input_before_clock(boundary: str) -> None:
    snapshot, args = synthetic_snapshot()
    oversized = b" " * 1_048_576 + b"{}"
    with pytest.raises(personal.PersonalPolicyError, match="byte limit"):
        if boundary == "context":
            personal.parse_personal_context(oversized)
        elif boundary == "snapshot":
            personal.build_personal_fixture(
                KEY, snapshot_json=oversized, **args, now=lambda: pytest.fail("clock")
            )
        elif boundary == "policy":
            personal.verify_personal_snapshot(snapshot, **{**args, "policy_json": oversized})
        else:
            personal.consume_personal_fixture(
                oversized, KEY, **args, now=lambda: pytest.fail("clock")
            )


def test_nested_raw_policy_limits_without_outer_raw_size_shortcut() -> None:
    snapshot, args = synthetic_snapshot()
    for raw, error in (
        (b"[" * 33 + b"0" + b"]" * 33, "depth"),
        (wire([0] * 10001), "member and element"),
        (b"1e999", "non-finite"),
    ):
        snapshot["policy"]["raw_json"] = raw.decode()
        args["policy_json"] = raw
        with pytest.raises(personal.PersonalPolicyError, match=error):
            personal.verify_personal_snapshot(snapshot, **args)


def test_minimum_32_byte_key_positive_and_wrong_key_refusal() -> None:
    snapshot, args = synthetic_snapshot()
    key = b"x" * 32
    raw = personal.build_personal_fixture(
        key,
        snapshot_json=wire(snapshot),
        **args,
        now=lambda: datetime.fromtimestamp(NOW, timezone.utc),
    )
    personal.consume_personal_fixture(raw, key, **args, now=lambda: NOW)
    with pytest.raises(personal.PersonalPolicyError, match="signature"):
        personal.consume_personal_fixture(raw, b"y" * 32, **args, now=lambda: NOW)


@pytest.mark.parametrize(
    "text,repeats", [("x" * 8192, 256), ("\x00" * 4096, 64), ("😀" * 4096, 32)],
    ids=["ascii-aggregate", "control-aggregate", "astral-aggregate"],
)
def test_canonical_aggregate_budget_refuses_before_encoder(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    repeats: int,
) -> None:
    # Shared references allocate only a few KiB here; their canonical expansion
    # would exceed the limit. No multi-GiB reproduction is necessary or allowed.
    def unexpected_encoding(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("oversized aggregate reached JSON encoder")

    monkeypatch.setattr(personal.json.JSONEncoder, "iterencode", unexpected_encoding)
    with pytest.raises(personal.PersonalPolicyError, match="byte limit"):
        personal.canonical_personal_json({"a": [text] * repeats})


def test_canonical_string_length_guard_precedes_scanning(monkeypatch: pytest.MonkeyPatch) -> None:
    # A small test budget isolates the constant-time length guard, while the
    # existing exact 1MiB tests retain the production boundary contract.
    monkeypatch.setattr(personal, "MAX_JSON_BYTES", 64)
    monkeypatch.setattr(
        personal, "ord", lambda _char: pytest.fail("oversized string scanned"), raising=False
    )
    with pytest.raises(personal.PersonalPolicyError, match="string exceeds byte limit"):
        personal.canonical_personal_json("x" * 65)


@pytest.mark.parametrize(
    "value",
    [
        "x" * (1_048_576 - 2),
        {"a": "x" * (1_048_576 - 8)},
        "\x00" * 174762 + "xx",
        "😀" * 87381 + "xx",
    ],
    ids=["ascii-boundary", "mapping-boundary", "control-boundary", "astral-boundary"],
)
def test_canonical_exact_byte_limit_including_escape_expansion(value: object) -> None:
    expected = wire(value)
    assert len(expected) == 1_048_576
    assert personal.canonical_personal_json(value) == expected
    if isinstance(value, dict):
        value["a"] += "x"
    else:
        value += "x"
    with pytest.raises(personal.PersonalPolicyError, match="byte limit"):
        personal.canonical_personal_json(value)


def test_canonical_scalar_count_matches_python_for_control_and_unicode_characters() -> None:
    values = [chr(codepoint) for codepoint in range(256)] + ["é", "e\u0301", "😀", "\U0010ffff"]
    assert personal.canonical_personal_json(values) == wire(values)
    # The same exact budget includes punctuation, booleans, null and numbers.
    sample = {"x": [None, True, False, 0, -1, 1.0, -0.0, 1e100, "\x7f"]}
    assert personal.canonical_personal_json(sample) == wire(sample)
