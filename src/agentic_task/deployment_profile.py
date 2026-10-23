"""Immutable repository bindings, not authority or runtime profile selection.

Only the reviewed pilot binding has active consumers. Explicit alternate
contexts support synthetic pure validation and disabled registration.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
import hashlib
import json
import re
from types import MappingProxyType
from typing import Any


class DeploymentProfileError(ValueError):
    """A deployment binding is malformed or outside reviewed active scope."""


def _text(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 256
        or any(ord(c) < 33 or ord(c) > 126 for c in value)
        or any(marker in value.lower() for marker in ("replace-", "placeholder", "<", ">", "${"))
    ):
        raise DeploymentProfileError(f"deployment {label} is invalid or unresolved")
    return value


def remote_identity(remote: object) -> tuple[str, str, str]:
    remote = _text(remote, "canonical remote")
    match = re.fullmatch(
        r"https://github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/([A-Za-z0-9][A-Za-z0-9._-]{0,99})\.git",
        remote,
    )
    if match is None or match[2] in {".", ".."} or match[2].endswith(".git"):
        raise DeploymentProfileError("deployment canonical remote must use its exact HTTPS form")
    return remote, match[1], match[2]


@dataclass(frozen=True, slots=True)
class DeploymentProfile:
    organization_id: str
    project_id: str
    canonical_remote: str
    git_host_repository_id: str
    github_owner: str
    github_repository: str
    service_identity: str
    target_branch: str
    policy_path: str
    integration_app_slug: str
    governance_check: str
    isolated_verification_check: str
    required_check_apps: Mapping[str, int]
    protection_selector: str = "github-classic-organization-v1"
    schema_version: str = "1"

    def __post_init__(self) -> None:
        for field in fields(self):
            if field.name != "required_check_apps":
                _text(getattr(self, field.name), field.name)
        if (
            self.schema_version != "1"
            or self.protection_selector not in {
                "github-classic-organization-v1",
                "personal-update-ruleset-plus-classic-v1",
            }
        ):
            raise DeploymentProfileError("unsupported deployment profile or protection selector")
        if remote_identity(self.canonical_remote)[1:] != (
            self.github_owner,
            self.github_repository,
        ):
            raise DeploymentProfileError("deployment owner/name conflicts with canonical remote")
        if re.fullmatch(r"[1-9][0-9]{0,19}", self.git_host_repository_id) is None:
            raise DeploymentProfileError(
                "deployment repository ID must be a canonical positive decimal string"
            )
        for label in ("organization_id", "project_id", "integration_app_slug"):
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", getattr(self, label)) is None:
                raise DeploymentProfileError(f"deployment {label} is invalid")
        if self.service_identity != f"github-app:{self.integration_app_slug}":
            raise DeploymentProfileError(
                "deployment service identity conflicts with integration App"
            )
        branch = self.target_branch
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch) is None
            or ".." in branch
            or "//" in branch
            or any(p.startswith(".") or p.endswith((".lock", ".")) for p in branch.split("/"))
            or branch.endswith("/")
            or branch == "HEAD"
        ):
            raise DeploymentProfileError("deployment target branch is invalid")
        if (
            not self.policy_path.startswith(".agents/")
            or ".." in self.policy_path
            or "//" in self.policy_path
            or not self.policy_path.endswith(".json")
            or re.fullmatch(r"[A-Za-z0-9._/-]+", self.policy_path) is None
        ):
            raise DeploymentProfileError("deployment policy path is invalid")
        if not isinstance(self.required_check_apps, Mapping) or not self.required_check_apps:
            raise DeploymentProfileError("deployment check producers must be a nonempty mapping")
        checks = dict(self.required_check_apps)
        for name, app in checks.items():
            _text(name, "check name")
            if isinstance(app, bool) or not isinstance(app, int) or app <= 0:
                raise DeploymentProfileError("deployment check App IDs must be positive integers")
        if (
            self.governance_check == self.isolated_verification_check
            or self.governance_check in checks
            or self.isolated_verification_check in checks
        ):
            raise DeploymentProfileError("deployment check names must be distinct")
        object.__setattr__(
            self, "required_check_apps", MappingProxyType(dict(sorted(checks.items())))
        )

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> DeploymentProfile:
        if not isinstance(value, Mapping) or set(value) != {f.name for f in fields(cls)}:
            raise DeploymentProfileError("deployment profile has missing or unknown fields")
        return cls(**dict(value))

    @classmethod
    def from_json(cls, value: str) -> DeploymentProfile:
        def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, item in pairs:
                if key in result:
                    raise DeploymentProfileError("duplicate deployment field or check name")
                result[key] = item
            return result

        try:
            return cls.from_mapping(json.loads(value, object_pairs_hook=unique))
        except (TypeError, json.JSONDecodeError) as exc:
            raise DeploymentProfileError("deployment profile is invalid JSON") from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            f.name: dict(self.required_check_apps)
            if f.name == "required_check_apps"
            else getattr(self, f.name)
            for f in fields(self)
        }

    @property
    def digest(self) -> str:
        """Local comparison only: this digest is not authenticated evidence."""
        return hashlib.sha256(
            json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    @property
    def identity(self) -> tuple[str, ...]:
        return (
            self.organization_id,
            self.project_id,
            self.canonical_remote,
            self.git_host_repository_id,
            self.service_identity,
            self.target_branch,
        )

    def require_manifest(self, manifest: Mapping[str, Any]) -> None:
        organization, repository = manifest.get("organization"), manifest.get("repository")
        if not isinstance(organization, Mapping) or not isinstance(repository, Mapping):
            raise DeploymentProfileError("manifest organization or repository is invalid")
        observed = (
            organization.get("id"),
            *(
                repository.get(name)
                for name in (
                    "project_id",
                    "canonical_remote",
                    "git_host_repository_id",
                    "service_identity",
                    "target_branch",
                )
            ),
        )
        if observed != self.identity:
            raise DeploymentProfileError("manifest is bound to another repository or organization")


PILOT_BOOTSTRAP = DeploymentProfile(
    organization_id="example-consumer-pilot-org",
    project_id="example-consumer-pilot",
    canonical_remote="https://github.com/TobiasEdman/example-consumer.git",
    git_host_repository_id="1000000001",
    github_owner="TobiasEdman",
    github_repository="example-consumer",
    service_identity="github-app:example-consumer-governance",
    target_branch="main",
    policy_path=".agents/agent-governance.json",
    integration_app_slug="example-consumer-governance",
    governance_check="agent-governance/quorum",
    isolated_verification_check="agent-governance/isolated-verification",
    required_check_apps={"lint": 15368, "project-build": 15368, "project-check": 15368},
)


def pilot_context(remote: object = PILOT_BOOTSTRAP.canonical_remote) -> DeploymentProfile:
    """Freeze a bootstrap, database-bound current, or signed proposed owner.

    This function validates syntax and reviewed settings; the caller must retain
    its existing database/signature checks to establish owner authority.
    """
    canonical, owner, repository = remote_identity(remote)
    if repository != PILOT_BOOTSTRAP.github_repository:
        raise DeploymentProfileError("repository is outside the pilot")
    return replace(PILOT_BOOTSTRAP, canonical_remote=canonical, github_owner=owner)


def require_pilot(profile: DeploymentProfile) -> None:
    if (
        type(profile) is not DeploymentProfile
        or profile.github_repository != PILOT_BOOTSTRAP.github_repository
        or profile != pilot_context(profile.canonical_remote)
    ):
        raise DeploymentProfileError(
            "active authority requires the exact reviewed pilot deployment"
        )


def lock_repository_registration(cursor: Any, profile: DeploymentProfile) -> None:
    """Both inserters take immutable identity, then project, then inspect aliases."""
    from agentic_task.postgres import lock_project

    cursor.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"repository:github.com:{profile.git_host_repository_id}",),
    )
    lock_project(cursor, profile.project_id)
    cursor.execute(
        "SELECT project_id FROM repositories WHERE git_host_repository_id=%s AND project_id<>%s",
        (profile.git_host_repository_id, profile.project_id),
    )
    if cursor.fetchone() is not None:
        raise DeploymentProfileError(
            "immutable repository ID is already registered to another project"
        )
