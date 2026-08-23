"""Deterministic, controller-owned construction of governed Git reverts."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlsplit


_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_RESOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_FIXED_GIT_ENVIRONMENT = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/nonexistent",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
}


class RollbackError(RuntimeError):
    """Stable redacted rollback failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RollbackExecution:
    head_sha: str
    base_sha: str
    target_sha: str
    target_branch: str
    paths: tuple[str, ...]
    published_ref: str
    verification_evidence: Mapping[str, Any]


class RollbackExecutor(Protocol):
    def execute(
        self,
        *,
        assignment: Mapping[str, Any],
        input_bundle: Mapping[str, Any],
        reason: str,
    ) -> RollbackExecution: ...


RollbackPublisher = Callable[..., str]


class GitRollbackExecutor:
    """Create an exact inverse commit without exposing Git authority to a model."""

    def __init__(
        self,
        repository: Path,
        publisher: RollbackPublisher,
        *,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        resolved = repository.resolve()
        if not repository.is_absolute() or not resolved.is_dir():
            raise ValueError("rollback repository must be an existing absolute directory")
        if not callable(publisher):
            raise ValueError("rollback publisher is required")
        self._repository = resolved
        self._publisher = publisher
        self._run = run

    def execute(
        self,
        *,
        assignment: Mapping[str, Any],
        input_bundle: Mapping[str, Any],
        reason: str,
    ) -> RollbackExecution:
        assignment_id, merge_id, target_branch, merge_sha, previous_sha, head_sha, paths = (
            _rollback_subject(assignment, input_bundle, reason)
        )
        with tempfile.TemporaryDirectory(prefix="agentic-rollback-") as temporary:
            temporary_path = Path(temporary)
            bare = temporary_path / "objects.git"
            worktree = temporary_path / "worktree"
            self._git(["init", "--bare", "--quiet", str(bare)], timeout=30)
            self._git(
                [
                    "-C",
                    str(bare),
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--force",
                    str(self._repository),
                    f"+{merge_sha}:refs/agentic/merge",
                ],
                timeout=60,
                local=True,
            )
            commit = self._git(
                [
                    "-C",
                    str(bare),
                    "show",
                    "--no-patch",
                    "--format=%H%n%P%n%T%n%ct",
                    "refs/agentic/merge",
                ],
                timeout=30,
            ).stdout.splitlines()
            if (
                len(commit) != 4
                or commit[0] != merge_sha
                or commit[1].split() != [previous_sha, head_sha]
                or not _FULL_SHA.fullmatch(commit[2])
                or not commit[3].isdigit()
            ):
                raise RollbackError(
                    "rollback_merge_mismatch", "rollback merge subject is not exact"
                )
            observed_paths = _nul_paths(
                self._git(
                    [
                        "-C",
                        str(bare),
                        "diff",
                        "--name-only",
                        "--no-renames",
                        "-z",
                        previous_sha,
                        merge_sha,
                        "--",
                    ],
                    timeout=60,
                ).stdout
            )
            if observed_paths != paths:
                raise RollbackError(
                    "rollback_path_mismatch", "rollback paths differ from trusted assignment"
                )
            self._git(
                [
                    "-C",
                    str(bare),
                    "worktree",
                    "add",
                    "--detach",
                    "--quiet",
                    str(worktree),
                    merge_sha,
                ],
                timeout=60,
            )
            self._git(
                [
                    "-C",
                    str(worktree),
                    "revert",
                    "--no-commit",
                    "--mainline",
                    "1",
                    merge_sha,
                ],
                timeout=120,
            )
            reverted_paths = _nul_paths(
                self._git(
                    [
                        "-C",
                        str(worktree),
                        "diff",
                        "--cached",
                        "--name-only",
                        "--no-renames",
                        "-z",
                        "--",
                    ],
                    timeout=60,
                ).stdout
            )
            if reverted_paths != paths:
                raise RollbackError(
                    "rollback_path_mismatch", "constructed revert changed unexpected paths"
                )
            tree_sha = self._git(["-C", str(worktree), "write-tree"], timeout=30).stdout.strip()
            if not _FULL_SHA.fullmatch(tree_sha):
                raise RollbackError("rollback_tree_invalid", "revert tree could not be verified")
            timestamp = str(int(commit[3]) + 1)
            identity_environment = {
                **_FIXED_GIT_ENVIRONMENT,
                "GIT_AUTHOR_NAME": "Agentic Governance",
                "GIT_AUTHOR_EMAIL": "governance@invalid",
                "GIT_AUTHOR_DATE": f"{timestamp} +0000",
                "GIT_COMMITTER_NAME": "Agentic Governance",
                "GIT_COMMITTER_EMAIL": "governance@invalid",
                "GIT_COMMITTER_DATE": f"{timestamp} +0000",
            }
            revert_sha = self._git(
                [
                    "-C",
                    str(bare),
                    "commit-tree",
                    tree_sha,
                    "-p",
                    merge_sha,
                ],
                timeout=30,
                environment=identity_environment,
                input_text=f"Governed revert of {merge_id}\n",
            ).stdout.strip()
            if not _FULL_SHA.fullmatch(revert_sha) or revert_sha == merge_sha:
                raise RollbackError(
                    "rollback_commit_invalid", "revert commit could not be verified"
                )
            metadata = self._git(
                [
                    "-C",
                    str(bare),
                    "show",
                    "--no-patch",
                    "--format=%H%n%P%n%T",
                    revert_sha,
                ],
                timeout=30,
            ).stdout.splitlines()
            if metadata != [revert_sha, merge_sha, tree_sha]:
                raise RollbackError(
                    "rollback_commit_mismatch", "constructed revert identity is not exact"
                )
            published_ref = self._publisher(
                repository=bare,
                assignment_id=assignment_id,
                commit_sha=revert_sha,
            )
        expected_ref = f"refs/heads/agentic-revert/{assignment_id}"
        if published_ref != expected_ref:
            raise RollbackError(
                "rollback_publish_mismatch", "publisher returned an unexpected branch"
            )
        evidence = {
            "hashes": {
                "revert_commit_sha": revert_sha,
                "revert_tree_sha": tree_sha,
                "input_bundle_sha256": _canonical_hash(input_bundle),
            },
            "commands": ["git revert --no-commit --mainline 1 <exact-merge-sha>"],
            "results": {
                "exact_merge_parents": True,
                "changed_paths_match": True,
                "deterministic_commit": True,
                "published_ref": published_ref,
            },
            "metadata": {"merge_id": merge_id, "assignment_id": assignment_id},
        }
        return RollbackExecution(
            head_sha=revert_sha,
            base_sha=merge_sha,
            target_sha=merge_sha,
            target_branch=target_branch,
            paths=paths,
            published_ref=published_ref,
            verification_evidence=evidence,
        )

    def _git(
        self,
        arguments: list[str],
        *,
        timeout: int,
        environment: Mapping[str, str] | None = None,
        input_text: str | None = None,
        local: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        command = [
            "git",
            "--no-replace-objects",
            "-c",
            "protocol.allow=never",
            "-c",
            "credential.helper=",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgSign=false",
        ]
        if local:
            command.extend(["-c", "protocol.file.allow=always"])
        result = self._run(
            [*command, *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=dict(environment or _FIXED_GIT_ENVIRONMENT),
            input=input_text,
        )
        if result.returncode != 0:
            raise RollbackError("rollback_git_failed", "deterministic rollback construction failed")
        return result


class HTTPSRollbackPublisher:
    """Publish only one exact controller-created commit to one bounded branch."""

    def __init__(
        self,
        remote_url: str,
        *,
        environment: Mapping[str, str] | None = None,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self._remote_url = _trusted_https_remote(remote_url)
        self._environment = _remote_git_environment(environment)
        self._run = run

    def __call__(self, *, repository: Path, assignment_id: str, commit_sha: str) -> str:
        if (
            not repository.is_absolute()
            or not repository.is_dir()
            or not _RESOURCE_ID.fullmatch(assignment_id)
            or not _FULL_SHA.fullmatch(commit_sha)
        ):
            raise RollbackError("rollback_publish_invalid", "rollback publish binding is invalid")
        target_ref = f"refs/heads/agentic-revert/{assignment_id}"
        command = [
            "git",
            "--no-replace-objects",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            "-c",
            "credential.helper=",
            "-c",
            "credential.useHttpPath=true",
            "-c",
            "http.followRedirects=false",
            "-c",
            "http.sslVerify=true",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(repository),
            "push",
            "--porcelain",
            self._remote_url,
            f"{commit_sha}:{target_ref}",
        ]
        result = self._run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
            env=self._environment,
        )
        if result.returncode != 0:
            raise RollbackError("rollback_publish_failed", "rollback branch could not be published")
        return target_ref


def _rollback_subject(
    assignment: Mapping[str, Any], input_bundle: Mapping[str, Any], reason: str
) -> tuple[str, str, str, str, str, str, tuple[str, ...]]:
    if not isinstance(reason, str) or reason != reason.strip() or not 1 <= len(reason) <= 500:
        raise RollbackError("rollback_reason_invalid", "rollback reason must be bounded text")
    assignment_id = assignment.get("assignment_id")
    purpose = assignment.get("purpose")
    checkout = input_bundle.get("checkout")
    diff = input_bundle.get("diff")
    workflow = input_bundle.get("workflow")
    merge = workflow.get("merge") if isinstance(workflow, Mapping) else None
    raw_paths = diff.get("changed_paths") if isinstance(diff, Mapping) else None
    if (
        not isinstance(assignment_id, str)
        or not _RESOURCE_ID.fullmatch(assignment_id)
        or purpose != "rollback"
        or not isinstance(checkout, Mapping)
        or not isinstance(merge, Mapping)
        or not isinstance(raw_paths, list)
        or not raw_paths
        or len(raw_paths) != len(set(raw_paths))
        or not all(isinstance(path, str) and path for path in raw_paths)
    ):
        raise RollbackError("rollback_subject_invalid", "rollback assignment is malformed")
    merge_id = merge.get("merge_id")
    target_branch = checkout.get("target_branch")
    merge_sha = merge.get("merge_commit_sha")
    previous_sha = merge.get("previous_target_sha")
    head_sha = merge.get("head_sha")
    if (
        not isinstance(merge_id, str)
        or not _RESOURCE_ID.fullmatch(merge_id)
        or not isinstance(target_branch, str)
        or not target_branch
        or not all(
            isinstance(value, str) and _FULL_SHA.fullmatch(value)
            for value in (merge_sha, previous_sha, head_sha)
        )
        or checkout.get("target_sha") != merge_sha
    ):
        raise RollbackError("rollback_subject_invalid", "rollback merge binding is malformed")
    return (
        assignment_id,
        merge_id,
        target_branch,
        str(merge_sha),
        str(previous_sha),
        str(head_sha),
        tuple(sorted(raw_paths)),
    )


def _nul_paths(value: str) -> tuple[str, ...]:
    paths = tuple(sorted(item for item in value.split("\0") if item))
    if not paths or len(paths) != len(set(paths)) or any("\n" in path for path in paths):
        raise RollbackError("rollback_path_invalid", "Git returned invalid rollback paths")
    return paths


def _canonical_hash(value: object) -> str:
    try:
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()
    except (TypeError, ValueError):
        raise RollbackError(
            "rollback_subject_invalid", "rollback input is not strict JSON"
        ) from None
    return hashlib.sha256(encoded).hexdigest()


def _trusted_https_remote(value: str) -> str:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except (TypeError, ValueError):
        raise ValueError("rollback remote must be an exact HTTPS Git URL") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or not parsed.path.startswith("/")
        or not parsed.path.endswith(".git")
        or parsed.query
        or parsed.fragment
        or parsed.hostname != parsed.hostname.lower()
    ):
        raise ValueError("rollback remote must be an exact HTTPS Git URL")
    return value


def _remote_git_environment(environment: Mapping[str, str] | None) -> dict[str, str]:
    result = dict(_FIXED_GIT_ENVIRONMENT)
    total_bytes = 0
    allowed_git = {"GIT_ASKPASS", "GIT_ASKPASS_REQUIRE", *result}
    for key, value in dict(environment or {}).items():
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
            or not isinstance(value, str)
            or "\0" in value
            or "\n" in value
        ):
            raise ValueError("rollback credential environment is malformed")
        upper = key.upper()
        if (
            upper.startswith(("LD_", "DYLD_", "PYTHON", "RUBY", "PERL"))
            or upper in {"BASH_ENV", "CDPATH", "ENV", "SHELLOPTS", "ZDOTDIR"}
            or (upper.startswith("GIT_") and upper not in allowed_git)
        ):
            raise ValueError("rollback credential environment contains an unsafe override")
        if upper in _FIXED_GIT_ENVIRONMENT:
            if value != _FIXED_GIT_ENVIRONMENT[upper]:
                raise ValueError("rollback Git security environment cannot be overridden")
        elif upper == "GIT_ASKPASS":
            if not Path(value).is_absolute():
                raise ValueError("rollback GIT_ASKPASS must be an absolute path")
            result[upper] = value
        elif upper == "GIT_ASKPASS_REQUIRE":
            if value != "force":
                raise ValueError("rollback GIT_ASKPASS_REQUIRE must be force")
            result[upper] = value
        else:
            result[key] = value
        total_bytes += len(key.encode()) + len(value.encode())
        if total_bytes > 65_536:
            raise ValueError("rollback credential environment exceeds its bound")
    if "GIT_ASKPASS" in result and result.get("GIT_ASKPASS_REQUIRE") != "force":
        raise ValueError("rollback GIT_ASKPASS requires fail-closed force mode")
    return result


__all__ = [
    "GitRollbackExecutor",
    "HTTPSRollbackPublisher",
    "RollbackError",
    "RollbackExecution",
    "RollbackExecutor",
]
