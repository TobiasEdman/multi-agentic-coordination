"""Create short-lived signed policy evidence from a read-only GitHub App.

This module is part of the reviewed wheel.  It never executes repository code,
consults PATH, or invokes ``gh``.  The verified launcher supplies external,
descriptor-bound key and output roots.
"""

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
import secrets
import stat
import sys
from typing import Any

from agentic_task.deployment_profile import (DeploymentProfile, DeploymentProfileError,
    PILOT_BOOTSTRAP, pilot_context, require_pilot)
from agentic_task.github_app import GitHubAppTransport
from agentic_task.github_integration import GitHubError
from agentic_task.governance_policy import validate_policy


PROJECT_ID = PILOT_BOOTSTRAP.project_id
ORGANIZATION_ID = PILOT_BOOTSTRAP.organization_id
GIT_HOST_REPOSITORY_ID = PILOT_BOOTSTRAP.git_host_repository_id
SERVICE_IDENTITY = PILOT_BOOTSTRAP.service_identity
INTEGRATION_APP_SLUG = PILOT_BOOTSTRAP.integration_app_slug
GITHUB_ACTIONS_APP_ID = 15368
TARGET_BRANCH = PILOT_BOOTSTRAP.target_branch
POLICY_PATH = PILOT_BOOTSTRAP.policy_path
GOVERNANCE_CHECK = PILOT_BOOTSTRAP.governance_check
REQUIRED_CHECK_APPS = dict(PILOT_BOOTSTRAP.required_check_apps)
MAX_EVIDENCE_TTL_SECONDS = 300
MAX_PRIVATE_FILE_BYTES = 65_536
_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_GITHUB_OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")


class VerificationError(RuntimeError):
    """Stable fail-closed operator verification error."""


def build_personal_fixture_bundle(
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
    ttl_seconds: int = 300,
) -> bytes:
    """Build synthetic offline evidence; this cannot authorize live operation."""
    from agentic_task.personal_ruleset_policy import build_personal_fixture

    return build_personal_fixture(
        key,
        snapshot_json=snapshot_json,
        context=context,
        expected_integration_app_id=expected_integration_app_id,
        expected_policy_commit=expected_policy_commit,
        expected_policy_blob_sha=expected_policy_blob_sha,
        expected_policy_hash=expected_policy_hash,
        policy_json=policy_json,
        now=now,
        ttl_seconds=ttl_seconds,
    )


def canonical_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def canonical_hash(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def pilot_repository_identity(repository: object) -> tuple[str, str]:
    try:
        if not isinstance(repository, str):
            raise DeploymentProfileError("invalid GitHub repository")
        context = pilot_context(f"https://github.com/{repository}.git")
        return repository, context.canonical_remote
    except DeploymentProfileError as exc:
        raise VerificationError(str(exc)) from exc


def sign_bundle(payload: Mapping[str, Any], key: bytes) -> str:
    if len(key) < 32:
        raise VerificationError("policy-evidence key must contain at least 32 bytes")
    digest = hmac.new(
        key,
        b"multi-agentic-policy-evidence-v1\0" + canonical_bytes(payload),
        hashlib.sha256,
    ).hexdigest()
    return f"hmac-sha256:{digest}"


def _commit_sha(branch: Mapping[str, Any]) -> str:
    commit = branch.get("commit")
    sha = commit.get("sha") if isinstance(commit, Mapping) else None
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise VerificationError("GitHub branch response lacks an immutable commit SHA")
    return sha


def _verify_protection(
    protection: Mapping[str, Any], *, integration_app_id: int, context: DeploymentProfile = PILOT_BOOTSTRAP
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
    contexts = status_checks.get("contexts") if isinstance(status_checks, Mapping) else None
    checks = status_checks.get("checks") if isinstance(status_checks, Mapping) else None
    observed: dict[str, int] = {}
    app_bound = isinstance(contexts, list) and not contexts and isinstance(checks, list)
    if app_bound:
        for item in checks:
            if (
                not isinstance(item, Mapping)
                or not isinstance(item.get("context"), str)
                or not isinstance(item.get("app_id"), int)
                or isinstance(item.get("app_id"), bool)
                or item["context"] in observed
            ):
                app_bound = False
                break
            observed[str(item["context"])] = int(item["app_id"])
    expected = {**dict(context.required_check_apps), context.governance_check: integration_app_id}
    app_bound = app_bound and observed == expected
    users = restrictions.get("users") if isinstance(restrictions, Mapping) else None
    teams = restrictions.get("teams") if isinstance(restrictions, Mapping) else None
    apps = restrictions.get("apps") if isinstance(restrictions, Mapping) else None
    app_only = (
        isinstance(apps, list)
        and len(apps) == 1
        and isinstance(apps[0], Mapping)
        and apps[0].get("slug") == context.integration_app_slug
        and apps[0].get("id") == integration_app_id
    )
    summary = {
        "strict_app_bound_status_checks": isinstance(status_checks, Mapping)
        and status_checks.get("strict") is True
        and app_bound,
        "pull_request_review_gate_absent": reviews is None,
        "integration_app_only": users == [] and teams == [] and app_only,
        "admins_enforced": isinstance(admins, Mapping) and admins.get("enabled") is True,
        "force_pushes_blocked": isinstance(force_pushes, Mapping)
        and force_pushes.get("enabled") is False,
        "deletions_blocked": isinstance(deletions, Mapping)
        and deletions.get("enabled") is False,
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
    gh_json: Callable[[str], Mapping[str, Any]],
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    context: DeploymentProfile | None = None,
) -> dict[str, Any]:
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or not 1 <= ttl_seconds <= MAX_EVIDENCE_TTL_SECONDS
    ):
        raise VerificationError("policy evidence TTL must be between 1 and 300 seconds")
    try:
        context = pilot_context(f"https://github.com/{repository}.git") if context is None else context
        require_pilot(context)
        if repository != f"{context.github_owner}/{context.github_repository}":
            raise DeploymentProfileError("repository conflicts with selected deployment context")
    except DeploymentProfileError as exc:
        raise VerificationError(str(exc)) from exc
    repository_full_name, canonical_remote = repository, context.canonical_remote
    repository_record = gh_json(f"repos/{repository_full_name}")
    owner = repository_record.get("owner")
    if (
        str(repository_record.get("id")) != context.git_host_repository_id
        or repository_record.get("full_name") != repository_full_name
        or repository_record.get("private") is not True
        or repository_record.get("default_branch") != context.target_branch
    ):
        raise VerificationError("authenticated repository identity does not match the pilot")
    if not isinstance(owner, Mapping) or owner.get("type") != "Organization":
        raise VerificationError(
            "private app-only branch restriction requires an organization-owned repository"
        )

    branch_endpoint = f"repos/{repository_full_name}/branches/{context.target_branch}"
    first_branch = gh_json(branch_endpoint)
    if first_branch.get("protected") is not True:
        raise VerificationError("main is not reported as a protected branch")
    commit = _commit_sha(first_branch)
    protection = gh_json(f"{branch_endpoint}/protection")
    protection_summary = _verify_protection(
        protection, integration_app_id=integration_app_id, context=context
    )
    content = gh_json(
        f"repos/{repository_full_name}/contents/{context.policy_path}?ref={commit}"
    )
    if content.get("encoding") != "base64" or not isinstance(content.get("content"), str):
        raise VerificationError("protected policy content is not base64 encoded")
    blob_sha = content.get("sha")
    if not isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
        raise VerificationError("protected policy content lacks an immutable blob SHA")
    try:
        decoded = base64.b64decode(str(content["content"]).replace("\n", ""), validate=True)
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
    if not isinstance(policy_repository, Mapping) or not all(
        (
            policy.get("project_id") == context.project_id,
            policy.get("service_identity") == context.service_identity,
            context.target_branch in policy.get("target_branches", []),
            policy_repository.get("canonical_remote") == canonical_remote,
            str(policy_repository.get("git_host_repository_id")) == context.git_host_repository_id,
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
        "organization_id": context.organization_id,
        "project_id": context.project_id,
        "canonical_remote": canonical_remote,
        "git_host_repository_id": context.git_host_repository_id,
        "target_branch": context.target_branch,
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
            "default_branch": context.target_branch,
            "branch_protected": True,
            "branch_protection_hash": canonical_hash(protection),
            "protection": protection_summary,
            "required_check_apps": dict(context.required_check_apps),
            "integration_app_id": integration_app_id,
            "integration_app_slug": context.integration_app_slug,
            "policy_blob_sha": blob_sha,
        },
    }
    return {**payload, "signature": sign_bundle(payload, key)}


def _open_private_root(path: Path, *, label: str) -> int:
    if not path.is_absolute() or path != Path(os.path.normpath(str(path))):
        raise VerificationError(f"{label} must be an absolute canonical directory")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_DIRECTORY", 0)
    )
    descriptor = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            metadata = os.fstat(child)
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid not in {0, os.geteuid()}
                or metadata.st_mode & 0o022
            ):
                os.close(child)
                raise VerificationError(f"{label} parent chain is not trusted")
            os.close(descriptor)
            descriptor = child
        root = os.fstat(descriptor)
        if root.st_uid != os.geteuid() or root.st_mode & 0o077:
            raise VerificationError(f"{label} must be an owner-only directory")
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _read_private_child(
    root: Path,
    root_fd: int,
    path: Path,
    *,
    label: str,
    minimum_bytes: int,
) -> bytes:
    if path.parent != root or path.name in {"", ".", ".."}:
        raise VerificationError(f"{label} must be a direct child of the trust root")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path.name, flags, dir_fd=root_fd)
    except OSError as exc:
        raise VerificationError(f"{label} could not be opened safely") from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077
            or metadata.st_nlink != 1
            or not minimum_bytes <= metadata.st_size <= MAX_PRIVATE_FILE_BYTES
        ):
            raise VerificationError(f"{label} must be a bounded owner-only regular file")
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            value = handle.read(MAX_PRIVATE_FILE_BYTES + 1).rstrip(b"\r\n")
    finally:
        os.close(descriptor)
    if not minimum_bytes <= len(value) <= MAX_PRIVATE_FILE_BYTES or b"\x00" in value:
        raise VerificationError(f"{label} contains invalid material")
    return value


def _write_bundle_at(
    output_root: Path,
    root_fd: int,
    output: Path,
    bundle: Mapping[str, Any],
    *,
    replace: bool,
    replace_if_sha256: str | None = None,
) -> None:
    if output.parent != output_root or output.name in {"", ".", ".."}:
        raise VerificationError("output must be a direct child of the output root")
    if replace and replace_if_sha256 is not None:
        raise VerificationError("replacement modes are mutually exclusive")
    if replace_if_sha256 is not None and not re.fullmatch(
        r"[0-9a-f]{64}", replace_if_sha256
    ):
        raise VerificationError("expected output SHA-256 is malformed")
    existing_identity: tuple[int, int] | None = None
    if replace or replace_if_sha256 is not None:
        try:
            existing = os.open(
                output.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=root_fd,
            )
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise VerificationError("existing output could not be opened safely") from exc
        else:
            try:
                metadata = os.fstat(existing)
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.geteuid()
                    or metadata.st_mode & 0o077
                    or metadata.st_nlink != 1
                    or metadata.st_size > MAX_PRIVATE_FILE_BYTES
                ):
                    raise VerificationError("existing output is not a private regular file")
                existing_identity = (metadata.st_dev, metadata.st_ino)
                if replace_if_sha256 is not None:
                    with os.fdopen(os.dup(existing), "rb") as handle:
                        observed = hashlib.file_digest(handle, "sha256").hexdigest()
                    if observed != replace_if_sha256:
                        raise VerificationError("existing output SHA-256 changed")
            finally:
                os.close(existing)
    else:
        try:
            existing = os.open(
                output.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=root_fd,
            )
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise VerificationError("output could not be inspected safely") from exc
        else:
            os.close(existing)
            raise VerificationError(
                "output already exists; use --replace-if-sha256 with its exact digest"
            )
    encoded = json.dumps(bundle, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    temporary = f".{output.name}.{secrets.token_hex(16)}.tmp"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=root_fd,
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        if existing_identity is None:
            try:
                os.link(
                    temporary,
                    output.name,
                    src_dir_fd=root_fd,
                    dst_dir_fd=root_fd,
                    follow_symlinks=False,
                )
            except FileExistsError as exc:
                raise VerificationError("output appeared during atomic publication") from exc
            os.unlink(temporary, dir_fd=root_fd)
        else:
            current = os.stat(output.name, dir_fd=root_fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != existing_identity:
                raise VerificationError("existing output changed before replacement")
            os.replace(temporary, output.name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
        os.fsync(root_fd)
    except Exception:
        try:
            os.unlink(temporary, dir_fd=root_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _positive(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise VerificationError(f"{label} must be a positive integer")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trust-root", type=Path, required=True)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--github-app-private-key-file", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--github-app-id", type=int, required=True)
    parser.add_argument("--github-installation-id", type=int, required=True)
    parser.add_argument("--integration-app-id", type=int, required=True)
    parser.add_argument("--ttl-seconds", type=int, default=MAX_EVIDENCE_TTL_SECONDS)
    parser.add_argument("--replace-if-sha256")
    arguments = parser.parse_args(argv)
    trust_fd = output_fd = -1
    try:
        repository, _ = pilot_repository_identity(arguments.repository)
        owner, name = repository.split("/", 1)
        trust_fd = _open_private_root(arguments.trust_root, label="policy trust root")
        output_fd = _open_private_root(arguments.output_root, label="policy output root")
        trust_identity = os.fstat(trust_fd)
        output_identity = os.fstat(output_fd)
        if (trust_identity.st_dev, trust_identity.st_ino) == (
            output_identity.st_dev,
            output_identity.st_ino,
        ):
            raise VerificationError("policy trust and output roots must be distinct")
        key = _read_private_child(
            arguments.trust_root,
            trust_fd,
            arguments.key_file,
            label="policy-evidence key",
            minimum_bytes=32,
        )
        app_key = _read_private_child(
            arguments.trust_root,
            trust_fd,
            arguments.github_app_private_key_file,
            label="GitHub App private key",
            minimum_bytes=256,
        )
        transport = GitHubAppTransport(
            owner=owner,
            repository=name,
            repository_id=int(GIT_HOST_REPOSITORY_ID),
            protected_branch=TARGET_BRANCH,
            app_id=_positive(arguments.github_app_id, "GitHub App ID"),
            installation_id=_positive(
                arguments.github_installation_id, "GitHub installation ID"
            ),
            private_key_pem=app_key,
            access_profile="policy-verifier",
        )
        bundle = build_signed_bundle(
            key,
            integration_app_id=_positive(
                arguments.integration_app_id, "integration GitHub App ID"
            ),
            repository=repository,
            ttl_seconds=arguments.ttl_seconds,
            gh_json=lambda endpoint: transport.request("GET", f"/{endpoint}"),
        )
        _write_bundle_at(
            arguments.output_root,
            output_fd,
            arguments.output,
            bundle,
            replace=False,
            replace_if_sha256=arguments.replace_if_sha256,
        )
    except (GitHubError, OSError, VerificationError, ValueError) as exc:
        print(f"policy verification failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if trust_fd >= 0:
            os.close(trust_fd)
        if output_fd >= 0:
            os.close(output_fd)
    print(f"wrote signed policy evidence to {arguments.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
