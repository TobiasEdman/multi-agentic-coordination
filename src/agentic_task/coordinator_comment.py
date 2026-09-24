"""Publish exact operator-authorized PR comment bytes from a verified profile.

Coordinator VERDICT comments carry protocol authority. This command authenticates
the publisher and destination, not the claimed reviewer runtime or independence.
It makes at most one POST per invocation. Lost responses require read-only
reconciliation; rerunning publish is a new publication, never an automatic retry.
"""

from __future__ import annotations

from dataclasses import fields
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Mapping, Sequence

from agentic_task.github_app import OperatorCommentTarget, OperatorCommentTransport
from agentic_task.verified_context import require_verified_repo
from agentic_task import verified_toolchain as toolchain


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _read_input(path: Path, *, limit: int, secret: bool = False) -> bytes:
    parent = toolchain._open_directory_chain(path.parent, "comment input parent")
    try:
        directory = os.fstat(parent)
        before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if before.st_uid != os.getuid():
            raise ValueError("comment input must be owned by the current operator")
        if secret and (
            directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700
            or stat.S_IMODE(before.st_mode) != 0o600
        ):
            raise ValueError("comment key requires owner-only directory and file")
        data = toolchain._read_regular_at(parent, path.name, path, max_bytes=limit)
        after = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (toolchain._config_marker(before) != toolchain._config_marker(after)
                or toolchain._config_marker(directory) != toolchain._config_marker(os.fstat(parent))):
            raise ValueError("comment input changed while reading")
        if not data:
            raise ValueError("comment input is empty")
        return data
    finally:
        os.close(parent)


def _inputs(values: Mapping[str, str]) -> tuple[OperatorCommentTarget, str, bytes]:
    repo = require_verified_repo(values["--repo"])
    if os.environ.get("AGENTIC_VERIFIED_MODE") != "1":
        raise ValueError("verified operator dispatch required")
    roots = json.loads(os.environ["AGENTIC_VERIFIED_COMMENT_ROOTS"])
    if (not isinstance(roots, list) or len(roots) != 6
            or any(not isinstance(root, str) for root in roots) or roots[0] != str(repo)):
        raise ValueError("verified operator roots missing")
    key_file = Path(values["--key-file"])
    intent_file, body_file = Path(values["--intent-file"]), Path(values["--body-file"])
    toolchain._require_disjoint_trust_root(
        key_file.parent, *(Path(root) for root in roots), intent_file.parent, body_file.parent,
    )
    raw_intent = _read_input(intent_file, limit=16 * 1024)
    if hashlib.sha256(raw_intent).hexdigest() != values["--intent-sha256"]:
        raise ValueError("comment intent digest mismatch")
    intent = json.loads(raw_intent.decode("utf-8", "strict"), object_pairs_hook=_unique_object)
    expected = {field.name for field in fields(OperatorCommentTarget)} | {
        "schema_version", "body_sha256", "remote",
    }
    if (not isinstance(intent, dict) or set(intent) != expected or intent["schema_version"] != "1"
            or not isinstance(intent["remote"], str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", intent["remote"]) is None):
        raise ValueError("comment intent schema mismatch")
    target = OperatorCommentTarget(**{
        field.name: intent[field.name] for field in fields(OperatorCommentTarget)
    })
    # require_verified_repo rejects unsafe Git configuration. Read *all* local
    # URL values as well: an extra or disagreeing push URL cannot be hidden by
    # `git config --get` returning only the last entry.
    git = os.environ["AGENTIC_GIT_EXECUTABLE"]
    for suffix in ("url", "pushurl"):
        observed = toolchain._run_bounded(
            [git, "-C", str(repo), "config", "--local", "--no-includes", "--get-all",
             f"remote.{intent['remote']}.{suffix}"],
            environment=dict(os.environ), max_bytes=4096, timeout=10,
        )
        if suffix == "pushurl" and observed.returncode == 1 and not observed.stdout:
            continue
        if observed.returncode != 0:
            raise ValueError("comment canonical remote unavailable")
        urls = observed.stdout.decode("utf-8", "strict").splitlines()
        if len(urls) != 1:
            raise ValueError("comment canonical remote is ambiguous")
        match = toolchain._CLAIM_AUTHORITY_REMOTE_URL_PATTERN.fullmatch(urls[0])
        if match is None or (match.group("owner"), match.group("repo")) != (
            target.owner, target.repository,
        ):
            raise ValueError("comment canonical remote differs from target")
    body = _read_input(body_file, limit=48_000)
    if (not isinstance(intent["body_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", intent["body_sha256"])
            or hashlib.sha256(body).hexdigest() != intent["body_sha256"]):
        raise ValueError("comment body digest mismatch")
    text = body.decode("utf-8", "strict")
    if not text.strip() or "\x00" in text:
        raise ValueError("comment body is invalid")
    key = _read_input(key_file, limit=64 * 1024, secret=True)
    require_verified_repo(repo)
    return target, text, key


def run(values: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    """Keep publication certainty independent of token cleanup success."""
    result: dict[str, Any] = {
        "schema_version": "1", "publication": "not_attempted", "cleanup": "not_needed",
        "operation": values["operation"], "intent_sha256": values["--intent-sha256"],
    }
    transport: OperatorCommentTransport | None = None
    try:
        target, body, key = _inputs(values)
        result.update({"repository": f"{target.owner}/{target.repository}",
                       "pr": target.pr_number, "head": target.head_sha,
                       "base_ref": target.base_ref, "base": target.base_sha,
                       "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()})
        transport = OperatorCommentTransport(target, body, private_key_pem=key)
        del key
        result["cleanup"] = "pending"
        transport.open_publisher()
        require_verified_repo(values["--repo"])
        if values["operation"] == "publish":
            artifact = transport.publish()
        else:
            artifact = transport.observe(int(values["--comment-id"]))
        result.update({"publication": "confirmed", "comment": artifact})
    except Exception:
        # No exception text: signer, filesystem and HTTP libraries can include
        # caller bytes or credentials in diagnostics. The receipt is sufficient
        # to distinguish a refusal from a possibly completed external effect.
        result["error"] = "operator_comment_failed"
        if transport is not None:
            if transport.post_attempted or values["operation"] == "observe":
                result["publication"] = "uncertain"
            if transport.observed_comment_id is not None:
                result["observed_comment_id"] = transport.observed_comment_id
    finally:
        if transport is not None:
            try:
                transport.close_publisher()
                result["cleanup"] = transport.cleanup_state
            except Exception:
                result["cleanup"] = "failed"
                result["cleanup_error"] = "operator_comment_cleanup_failed"
    return (0 if result["publication"] == "confirmed" and result["cleanup"] == "completed"
            else 1), result


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--help"], ["-h"]):
        print("agentic-coordinator-comment publish|observe --repo PATH --intent-file PATH "
              "--intent-sha256 HEX --body-file PATH --key-file PATH [--comment-id ID]")
        return 0
    try:
        values = toolchain._coordinator_comment_arguments(arguments)
    except (ValueError, toolchain.VerificationError):
        print(json.dumps({"error": "invalid_comment_arguments", "publication": "not_attempted"}))
        return 2
    code, receipt = run(values)
    print(json.dumps(receipt, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
