#!/usr/bin/env python3
"""Produce signed, read-only GitHub evidence for pilot policy activation."""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any

from agentic_task.governance_policy import validate_policy


PROJECT_ID = "example-consumer-pilot"
ORGANIZATION_ID = "example-consumer-pilot-org"
GIT_HOST_REPOSITORY_ID = "1000000001"
SERVICE_IDENTITY = "github-app:example-consumer-governance"
INTEGRATION_APP_SLUG = "example-consumer-governance"
GITHUB_ACTIONS_APP_ID = 15368
TARGET_BRANCH = "main"
POLICY_PATH = ".agents/agent-governance.json"
GOVERNANCE_CHECK = "agent-governance/quorum"
REQUIRED_CHECK_APPS = {
    "lint": GITHUB_ACTIONS_APP_ID,
    "project-build": GITHUB_ACTIONS_APP_ID,
    "project-check": GITHUB_ACTIONS_APP_ID,
}
MAX_EVIDENCE_TTL_SECONDS = 300
_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_GITHUB_OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")


class VerificationError(RuntimeError):
    pass


def canonical_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def canonical_hash(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def pilot_repository_identity(repository: object) -> tuple[str, str]:
    """Return the exact user-selected owner plus immutable pilot repository name."""

    if not isinstance(repository, str) or repository != repository.strip():
        raise VerificationError("GitHub repository must be an exact owner/name binding")
    parts = repository.split("/")
    if (
        len(parts) != 2
        or _GITHUB_OWNER_RE.fullmatch(parts[0]) is None
        or parts[1] != "example-consumer"
    ):
        raise VerificationError("GitHub repository must be an exact owner/example-consumer binding")
    canonical_remote = f"https://github.com/{repository}.git"
    return repository, canonical_remote


def sign_bundle(payload: Mapping[str, Any], key: bytes) -> str:
    if len(key) < 32:
        raise VerificationError("policy-evidence key must contain at least 32 bytes")
    digest = hmac.new(
        key,
        b"multi-agentic-policy-evidence-v1\0" + canonical_bytes(payload),
        hashlib.sha256,
    ).hexdigest()
    return f"hmac-sha256:{digest}"


def _gh_json(endpoint: str) -> dict[str, Any]:
    result = subprocess.run(
        [
            "gh",
            "api",
            "--method",
            "GET",
            "-H",
            "X-GitHub-Api-Version: 2026-03-10",
            endpoint,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        raise VerificationError(f"authenticated GitHub lookup failed for {endpoint}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise VerificationError("GitHub returned invalid JSON") from exc
    if not isinstance(value, dict):
        raise VerificationError("GitHub returned an unexpected response shape")
    return value


def _commit_sha(branch: Mapping[str, Any]) -> str:
    commit = branch.get("commit")
    sha = commit.get("sha") if isinstance(commit, Mapping) else None
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise VerificationError("GitHub branch response lacks an immutable commit SHA")
    return sha


def _verify_protection(
    protection: Mapping[str, Any], *, integration_app_id: int
) -> dict[str, bool]:
    if (
        not isinstance(integration_app_id, int)
        or isinstance(integration_app_id, bool)
        or integration_app_id <= 0
    ):
        raise VerificationError("integration GitHub App ID must be a positive integer")
    status_checks = protection.get("required_status_checks")
    reviews = protection.get("required_pull_request_reviews")
    restrictions = protection.get("restrictions")
    admins = protection.get("enforce_admins")
    force_pushes = protection.get("allow_force_pushes")
    deletions = protection.get("allow_deletions")
    contexts: Any = None
    checks: Any = None
    if isinstance(status_checks, Mapping):
        contexts = status_checks.get("contexts")
        checks = status_checks.get("checks")
    observed_checks: dict[str, int] = {}
    app_bound_checks = isinstance(contexts, list) and not contexts and isinstance(checks, list)
    if app_bound_checks:
        for value in checks:
            if (
                not isinstance(value, Mapping)
                or set(value) < {"context", "app_id"}
                or not isinstance(value.get("context"), str)
                or not isinstance(value.get("app_id"), int)
                or isinstance(value.get("app_id"), bool)
                or value["context"] in observed_checks
            ):
                app_bound_checks = False
                break
            observed_checks[value["context"]] = value["app_id"]
    expected_checks = {**REQUIRED_CHECK_APPS, GOVERNANCE_CHECK: integration_app_id}
    app_bound_checks = app_bound_checks and observed_checks == expected_checks
    restricted_users = restrictions.get("users") if isinstance(restrictions, Mapping) else None
    restricted_teams = restrictions.get("teams") if isinstance(restrictions, Mapping) else None
    restricted_apps = restrictions.get("apps") if isinstance(restrictions, Mapping) else None
    restricted_app_matches = (
        isinstance(restricted_apps, list)
        and len(restricted_apps) == 1
        and isinstance(restricted_apps[0], Mapping)
        and restricted_apps[0].get("slug") == INTEGRATION_APP_SLUG
        and restricted_apps[0].get("id") == integration_app_id
    )
    summary = {
        "strict_app_bound_status_checks": isinstance(status_checks, Mapping)
        and status_checks.get("strict") is True
        and app_bound_checks,
        # Service attestations are the review authority. A GitHub PR-review
        # gate would block the integration app's exact-SHA direct ref update.
        "pull_request_review_gate_absent": reviews is None,
        "integration_app_only": restricted_users == []
        and restricted_teams == []
        and restricted_app_matches,
        "admins_enforced": isinstance(admins, Mapping) and admins.get("enabled") is True,
        "force_pushes_blocked": isinstance(force_pushes, Mapping)
        and force_pushes.get("enabled") is False,
        "deletions_blocked": isinstance(deletions, Mapping) and deletions.get("enabled") is False,
    }
    if not all(summary.values()):
        raise VerificationError("main branch protection does not satisfy the pilot baseline")
    return summary


def build_signed_bundle(
    key: bytes,
    *,
    integration_app_id: int,
    repository: str,
    ttl_seconds: int = MAX_EVIDENCE_TTL_SECONDS,
    gh_json: Callable[[str], dict[str, Any]] = _gh_json,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict[str, Any]:
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or ttl_seconds <= 0
        or ttl_seconds > MAX_EVIDENCE_TTL_SECONDS
    ):
        raise VerificationError("policy evidence TTL must be between 1 and 300 seconds")
    repository_full_name, canonical_remote = pilot_repository_identity(repository)
    repository_record = gh_json(f"repos/{repository_full_name}")
    owner = repository_record.get("owner")
    if (
        str(repository_record.get("id")) != GIT_HOST_REPOSITORY_ID
        or repository_record.get("full_name") != repository_full_name
        or repository_record.get("private") is not True
        or repository_record.get("default_branch") != TARGET_BRANCH
    ):
        raise VerificationError("authenticated repository identity does not match the pilot")
    if not isinstance(owner, Mapping) or owner.get("type") != "Organization":
        raise VerificationError(
            "private app-only branch restriction requires an organization-owned repository"
        )

    branch_endpoint = f"repos/{repository_full_name}/branches/{TARGET_BRANCH}"
    first_branch = gh_json(branch_endpoint)
    if first_branch.get("protected") is not True:
        raise VerificationError("main is not reported as a protected branch")
    commit = _commit_sha(first_branch)
    protection = gh_json(
        f"repos/{repository_full_name}/branches/{TARGET_BRANCH}/protection"
    )
    protection_summary = _verify_protection(protection, integration_app_id=integration_app_id)

    content = gh_json(f"repos/{repository_full_name}/contents/{POLICY_PATH}?ref={commit}")
    if content.get("encoding") != "base64" or not isinstance(content.get("content"), str):
        raise VerificationError("protected policy content is not base64 encoded")
    blob_sha = content.get("sha")
    if not isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
        raise VerificationError("protected policy content lacks an immutable blob SHA")
    try:
        decoded = base64.b64decode(content["content"].replace("\n", ""), validate=True)
        policy = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VerificationError("protected policy content is invalid") from exc
    if not isinstance(policy, dict):
        raise VerificationError("protected policy must be a JSON object")
    try:
        validate_policy(policy)
    except Exception as exc:
        raise VerificationError("protected policy does not satisfy the canonical schema") from exc

    policy_repository = policy.get("repository")
    if not isinstance(policy_repository, Mapping):
        raise VerificationError("protected policy repository binding is missing")
    if not all(
        (
            policy.get("project_id") == PROJECT_ID,
            policy.get("service_identity") == SERVICE_IDENTITY,
            TARGET_BRANCH in policy.get("target_branches", []),
            policy_repository.get("canonical_remote") == canonical_remote,
            str(policy_repository.get("git_host_repository_id")) == GIT_HOST_REPOSITORY_ID,
        )
    ):
        raise VerificationError("protected policy is bound to another authority domain")

    second_branch = gh_json(branch_endpoint)
    if second_branch.get("protected") is not True or _commit_sha(second_branch) != commit:
        raise VerificationError("main changed while protected policy evidence was collected")

    timestamp = now()
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise VerificationError("verification clock must be timezone-aware")
    verified_at = int(timestamp.astimezone(timezone.utc).timestamp())
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "organization_id": ORGANIZATION_ID,
        "project_id": PROJECT_ID,
        "canonical_remote": canonical_remote,
        "git_host_repository_id": GIT_HOST_REPOSITORY_ID,
        "target_branch": TARGET_BRANCH,
        "policy_commit": commit,
        "policy": policy,
        "verified_at": verified_at,
        "expires_at": verified_at + ttl_seconds,
        "verification": {
            "source": "authenticated-github-api",
            "repository_full_name": repository_full_name,
            "repository_private": True,
            "repository_owner_type": "Organization",
            "organization_owned": True,
            "default_branch": TARGET_BRANCH,
            "branch_protected": True,
            "branch_protection_hash": canonical_hash(protection),
            "protection": protection_summary,
            "required_check_apps": REQUIRED_CHECK_APPS,
            "integration_app_id": integration_app_id,
            "integration_app_slug": INTEGRATION_APP_SLUG,
            "policy_blob_sha": blob_sha,
        },
    }
    return {**payload, "signature": sign_bundle(payload, key)}


def _read_key(path: Path) -> bytes:
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise VerificationError("policy-evidence key must be an owner-only regular file")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise VerificationError("policy-evidence key file is unreadable") from exc
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_mode & 0o077
            or (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino)
        ):
            raise VerificationError("policy-evidence key changed while it was opened")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            key = handle.read().rstrip(b"\r\n")
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(key) < 32 or b"\x00" in key:
        raise VerificationError("policy-evidence key contains invalid material")
    return key


def _write_bundle(path: Path, bundle: Mapping[str, Any], *, replace: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    encoded = json.dumps(bundle, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    if path.exists() or path.is_symlink():
        if not replace:
            raise VerificationError("output already exists; use --replace for an audited refresh")
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise VerificationError("existing output must be a private regular file")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise VerificationError("temporary output collision") from exc
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--repository",
        required=True,
        help="exact approved GitHub owner/example-consumer binding",
    )
    parser.add_argument("--integration-app-id", type=int, required=True)
    parser.add_argument("--ttl-seconds", type=int, default=MAX_EVIDENCE_TTL_SECONDS)
    parser.add_argument("--replace", action="store_true")
    arguments = parser.parse_args(argv)
    try:
        bundle = build_signed_bundle(
            _read_key(arguments.key_file),
            integration_app_id=arguments.integration_app_id,
            repository=arguments.repository,
            ttl_seconds=arguments.ttl_seconds,
        )
        _write_bundle(arguments.output, bundle, replace=arguments.replace)
    except VerificationError as exc:
        print(f"policy verification failed: {exc}", file=sys.stderr)
        return 1
    print(f"wrote signed policy evidence to {arguments.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
