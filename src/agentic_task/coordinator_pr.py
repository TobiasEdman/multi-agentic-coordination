"""Exact-intent PR publication through the verified operator runtime only.

The intent digest binds bytes, not approval. Observation cannot attribute a PR
creation to an earlier invocation. This module never publishes a branch.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Mapping, Sequence

from agentic_task import verified_toolchain as toolchain
from agentic_task.github_app import OperatorPRTarget, OperatorPRTransport
from agentic_task.verified_context import require_verified_repo

_ROOT_NAMES = (
    "AGENTIC_VERIFIED_REPO", "AGENTIC_VERIFIED_OPERATOR_PREFIX",
    "AGENTIC_VERIFIED_RUNTIME_ROOT", "AGENTIC_VERIFIED_RELEASE_ROOT",
    "AGENTIC_VERIFIED_GIT_DIR", "AGENTIC_VERIFIED_GIT_COMMON_DIR",
)


def parse_arguments(arguments: Sequence[str]) -> dict[str, str]:
    """Delegate to the exact grammar used before the verified child import."""
    return toolchain._coordinator_pr_arguments(list(arguments))


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate PR intent JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError("nonfinite PR intent JSON value")


@dataclass(frozen=True)
class _Snapshot:
    data: bytes
    file_marker: str
    directory_marker: str


def _read_input(path: Path, *, limit: int, secret: bool = False) -> _Snapshot:
    parent = toolchain._open_directory_chain(path.parent, "PR input parent")
    try:
        directory = os.fstat(parent)
        before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if before.st_uid != os.getuid():
            raise ValueError("PR input must be owned by the current operator")
        if secret and (
            directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700
            or stat.S_IMODE(before.st_mode) != 0o600
        ):
            raise ValueError("PR key requires owner-only directory and file")
        data = toolchain._read_regular_at(parent, path.name, path, max_bytes=limit)
        marker = toolchain._config_marker(before)
        directory_marker = toolchain._config_marker(directory)
        if (marker != toolchain._config_marker(os.stat(path.name, dir_fd=parent, follow_symlinks=False))
                or directory_marker != toolchain._config_marker(os.fstat(parent))):
            raise ValueError("PR input changed while reading")
        if not data:
            raise ValueError("PR input is empty")
        return _Snapshot(data, marker, directory_marker)
    finally:
        os.close(parent)


def _context(values: Mapping[str, str]) -> Path:
    if (os.environ.get("AGENTIC_VERIFIED_MODE") != "1"
            or not os.environ.get("AGENTIC_VERIFIED_REPO")
            or values["--repo"] != os.environ["AGENTIC_VERIFIED_REPO"]):
        raise ValueError("verified operator repository dispatch required")
    repo = require_verified_repo(values["--repo"])
    roots = json.loads(os.environ["AGENTIC_VERIFIED_PR_ROOTS"])
    if (not isinstance(roots, list) or len(roots) != 6
            or any(not isinstance(root, str) or not root for root in roots)
            or roots != [os.environ.get(name) for name in _ROOT_NAMES]):
        raise ValueError("verified PR operator roots missing or changed")
    toolchain._require_disjoint_trust_root(
        Path(values["--key-file"]).parent, *(Path(root) for root in roots),
        Path(values["--intent-file"]).parent, Path(values["--body-file"]).parent,
    )
    return repo


def _git(repo: Path, *arguments: str):
    # The launcher supplies the executable and sanitized environment. No shell,
    # credential helper, fetch, network access or caller-PATH lookup is involved.
    return toolchain._run_bounded(
        [os.environ["AGENTIC_GIT_EXECUTABLE"], "-C", str(repo), *arguments],
        environment=dict(os.environ), max_bytes=4096, timeout=10,
    )


def _require_local(repo: Path, target: OperatorPRTarget, remote: str, *, head: bool) -> None:
    for suffix in ("url", "pushurl"):
        observed = _git(repo, "config", "--local", "--no-includes", "--get-all",
                        f"remote.{remote}.{suffix}")
        if suffix == "pushurl" and observed.returncode == 1 and not observed.stdout:
            continue
        urls = observed.stdout.decode("utf-8", "strict").splitlines()
        if observed.returncode != 0 or not urls:
            raise ValueError("PR canonical remote unavailable")
        for url in urls:
            match = toolchain._CLAIM_AUTHORITY_REMOTE_URL_PATTERN.fullmatch(url)
            if match is None or (match.group("owner"), match.group("repo")) != (
                target.owner, target.repository,
            ):
                raise ValueError("PR canonical remote differs from target")
    for name in (target.head_ref, target.base_ref):
        if _git(repo, "check-ref-format", "refs/heads/" + name).returncode != 0:
            raise ValueError("PR ref is not Git-valid")
    if head:
        branch = _git(repo, "symbolic-ref", "--quiet", "HEAD")
        commit = _git(repo, "rev-parse", "--verify", "HEAD^{commit}")
        if (branch.returncode != 0 or commit.returncode != 0
                or branch.stdout != ("refs/heads/" + target.head_ref + "\n").encode()
                or commit.stdout != (target.head_sha + "\n").encode()):
            raise ValueError("PR local head differs from intent")


@dataclass(frozen=True)
class _Inputs:
    target: OperatorPRTarget
    body: str
    remote: str
    intent: _Snapshot
    body_snapshot: _Snapshot
    key: _Snapshot


def _inputs(values: Mapping[str, str]) -> _Inputs:
    repo = _context(values)
    raw = _read_input(Path(values["--intent-file"]), limit=16 * 1024)
    if hashlib.sha256(raw.data).hexdigest() != values["--intent-sha256"]:
        raise ValueError("PR intent digest mismatch")
    try:
        intent = json.loads(raw.data.decode("utf-8", "strict"),
                            object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except RecursionError:
        raise ValueError("PR intent nesting exceeds parser bounds") from None
    expected = {field.name for field in fields(OperatorPRTarget)} | {
        "schema_version", "body_sha256", "remote",
    }
    if (not isinstance(intent, dict) or set(intent) != expected or intent["schema_version"] != "1"
            or not isinstance(intent["remote"], str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", intent["remote"]) is None):
        raise ValueError("PR intent schema mismatch")
    target = OperatorPRTarget(**{field.name: intent[field.name] for field in fields(OperatorPRTarget)})
    _require_local(repo, target, intent["remote"], head=values["operation"] == "create")
    body = _read_input(Path(values["--body-file"]), limit=48_000)
    if (not isinstance(intent["body_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", intent["body_sha256"])
            or hashlib.sha256(body.data).hexdigest() != intent["body_sha256"]):
        raise ValueError("PR body digest mismatch")
    text = body.data.decode("utf-8", "strict")
    if not text.strip() or "\x00" in text:
        raise ValueError("PR body is invalid")
    key = _read_input(Path(values["--key-file"]), limit=64 * 1024, secret=True)
    require_verified_repo(repo)
    return _Inputs(target, text, intent["remote"], raw, body, key)


def _revalidate(values: Mapping[str, str], original: _Inputs) -> None:
    # Repeat the complete boundary, including bytes and metadata. Even replacing
    # a file with identical bytes during authentication requires a new invocation.
    if _inputs(values) != original:
        raise ValueError("PR input snapshot changed before publication")
    repo = _context(values)
    _require_local(repo, original.target, original.remote, head=values["operation"] == "create")


def run(values: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    result: dict[str, Any] = {
        "schema_version": "1", "operation": values["operation"],
        "intent_sha256": values["--intent-sha256"], "publication": "not_attempted",
        "tuple": "unverified", "cleanup": "not_needed",
        "creator_attribution": "not_established",
    }
    transport: OperatorPRTransport | None = None
    try:
        inputs = _inputs(values)
        transport = OperatorPRTransport(inputs.target, inputs.body, private_key_pem=inputs.key.data)
        transport.open_publisher()
        if values["operation"] == "create":
            transport.create(before_publish=lambda: _revalidate(values, inputs))
        else:
            _revalidate(values, inputs)
            transport.observe(int(values["--pr-number"]))
    except Exception:
        result["error"] = "PR operation failed; reconcile observations before any new creation"
    finally:
        if transport is not None:
            try:
                transport.close_publisher()
            except Exception:
                result["cleanup_error"] = "installation-token cleanup could not be confirmed"
            result.update(publication=transport.publication_state, tuple=transport.tuple_state,
                          cleanup=transport.cleanup_state)
            if transport.observed_pr is not None:
                result["observed_pr"] = dict(transport.observed_pr)
            if transport.publication_state == "confirmed":
                result["creator_attribution"] = "this_invocation"
    success = (result["publication"] in {"confirmed", "observed"}
               and result["tuple"] == "current" and result["cleanup"] == "completed"
               and "error" not in result)
    return (0 if success else 1), result


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--help"], ["-h"]):
        print("agentic-coordinator-pr create|observe --repo ABS --intent-file ABS "
              "--intent-sha256 SHA256 --body-file ABS --key-file ABS [--pr-number NUMBER]")
        return 0
    try:
        values = parse_arguments(arguments)
    except Exception:
        print(json.dumps({"error": "invalid coordinator PR arguments", "publication": "not_attempted"}))
        return 2
    code, receipt = run(values)
    print(json.dumps(receipt, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
