"""Source-only primitive checks; no live credentials or review authority.

Filesystem assertions use real disposable files, Git repositories and the
existing verified-environment fixture. Fault hooks delegate to the real I/O
unless the particular test deliberately injects one failing syscall.
"""
from __future__ import annotations

import errno
from dataclasses import asdict
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from agentic_task import comms_protocol as canonical
from agentic_task import review_workflow as workflow
from agentic_task import verified_toolchain as toolchain
from agentic_task.verified_context import VerifiedContextError
from tests.test_installed_review_resources import (
    _activate_verified_environment, _git, _repository, _verified_environment,
)
from tests import test_review_workflow_reads as read_fixtures
from tests import test_review_gate_reader as gate_fixtures
from tests.test_review_workflow_reads import pem as pem


ROLES = {
    "prepare": ("reviewer", "reader"),
    "publish": ("reviewer", "reader", "coordinator"),
    "integrate": ("reviewer", "reader", "coordinator"),
    "observe": ("reader",),
}
ROOT_NAMES = (
    "AGENTIC_VERIFIED_REPO", "AGENTIC_VERIFIED_OPERATOR_PREFIX",
    "AGENTIC_VERIFIED_RUNTIME_ROOT", "AGENTIC_VERIFIED_RELEASE_ROOT",
    "AGENTIC_VERIFIED_GIT_DIR", "AGENTIC_VERIFIED_GIT_COMMON_DIR",
)
DIGEST = "a" * 64


def request_record(operation="prepare", *, root=Path("/fixture"), runtime="claude"):
    payloads = {
        "prepare": {"decision": "PASS", "author_runtime": "codex",
                    "body_file": str(root / "body.txt"), "intent_file": str(root / "intent.json")},
        "publish": {"body_file": str(root / "body.txt"), "body_sha256": "b" * 64,
                    "intent_file": str(root / "intent.json"), "intent_sha256": "c" * 64},
        "integrate": {},
        "observe": {"prior_receipt_file": str(root / "prior/receipt.json"),
                    "prior_receipt_sha256": "d" * 64},
    }
    return {
        "schema_version": "1", "operation": operation, "remote": "origin", "runtime": runtime,
        "target": {"owner": "Example", "repository": "project", "repository_id": 101,
                   "repository_node_id": "R_101", "pr_number": 42, "pr_id": 2042,
                   "pr_node_id": "PR_2042", "head_ref": "agent/te/codex/feature",
                   "head_sha": "a" * 40, "base_ref": "main", "base_sha": "b" * 40},
        "reviewer": {"app_id": 11, "node_id": "A_11", "slug": canonical.RUNTIME_APP_SLUGS[runtime]},
        "reader": {"app_id": 12, "node_id": "A_12", "slug": "bounded-reader", "installation_id": 120},
        "coordinator": {"app_id": 13, "node_id": "A_13", "slug": "multi-agentic-coordinator",
                        "installation_id": 130, "bot_id": 113, "bot_node_id": "BOT_113"},
        "payload": payloads[operation],
    }


def parsed_request(operation="prepare", *, root=Path("/fixture")):
    return workflow.parse_request(json.dumps(request_record(operation, root=root)).encode(), operation)


def argument_list(operation="prepare"):
    values = {"--repo": "/fixture/repo", "--request-file": "/fixture/request.json",
              "--request-sha256": DIGEST, "--receipt": "/fixture/receipt"}
    values.update({f"--{role}-key-file": f"/keys/{role}.pem" for role in ROLES[operation]})
    return [operation, *(item for pair in values.items() for item in pair)]


def private_file(root, name="input", data=b"non-secret fixture\n"):
    root.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)
    path = root / name
    path.write_bytes(data)
    path.chmod(0o600)
    return path


@pytest.mark.parametrize("operation", tuple(ROLES))
def test_each_operation_accepts_only_its_exact_roles_in_any_order(operation):
    arguments = argument_list(operation)
    pairs = list(zip(arguments[1::2], arguments[2::2]))
    reverse = [operation, *(item for pair in reversed(pairs) for item in pair)]
    expected = {"operation": operation, **dict(pairs)}
    assert workflow.parse_arguments(arguments) == expected
    assert workflow.parse_arguments(reverse) == expected


@pytest.mark.parametrize("operation", tuple(ROLES))
@pytest.mark.parametrize("change", ("missing", "duplicate", "unknown", "positional", "help", "equals", "abbreviation"))
def test_launcher_refuses_ambiguous_or_open_ended_options(operation, change):
    arguments = argument_list(operation)
    if change == "missing":
        arguments = arguments[:-2]
    elif change == "duplicate":
        arguments[-2:] = arguments[1:3]
    elif change == "unknown":
        arguments[-2] = "--bearer"
    elif change == "positional":
        arguments.append("extra")
    elif change == "help":
        arguments.append("--help")
    elif change == "equals":
        arguments[1:3] = ["--repo=/fixture/repo"]
    else:
        arguments[1] = "--rep"
    with pytest.raises(workflow.WorkflowError, match="^invalid-options$"):
        workflow.parse_arguments(arguments)


@pytest.mark.parametrize("operation", ("prepare", "observe"))
def test_read_only_roles_cannot_accept_a_coordinator_key(operation):
    arguments = argument_list(operation)
    arguments[-2] = "--coordinator-key-file"
    with pytest.raises(workflow.WorkflowError, match="^invalid-options$"):
        workflow.parse_arguments(arguments)


@pytest.mark.parametrize("arguments", ([], ["unknown"], ["--help"], ["Prepare"]))
def test_argument_parser_refuses_unsupported_operation(arguments):
    with pytest.raises(workflow.WorkflowError, match="^invalid-operation$"):
        workflow.parse_arguments(arguments)


@pytest.mark.parametrize("digest", ("A" * 64, "a" * 63, "a" * 65, "z" * 64))
def test_request_digest_must_be_exact_lowercase_sha256(digest):
    arguments = argument_list()
    arguments[arguments.index("--request-sha256") + 1] = digest
    with pytest.raises(workflow.WorkflowError, match="^invalid-request-digest$"):
        workflow.parse_arguments(arguments)


@pytest.mark.parametrize("path", ("relative/file", "/fixture/../file", "/fixture//file", "/fixture/./file", "/fixture/file/"))
def test_launcher_rejects_non_normalized_path_spellings(path):
    arguments = argument_list()
    arguments[2] = path
    with pytest.raises(workflow.WorkflowError, match="^invalid-path$"):
        workflow.parse_arguments(arguments)


@pytest.mark.parametrize("operation", tuple(ROLES))
def test_request_parser_preserves_complete_typed_expectations(operation):
    record = request_record(operation)
    result = workflow.parse_request(json.dumps(record).encode(), operation)
    assert result.operation == operation
    assert result.remote == "origin"
    assert result.payload == record["payload"]
    assert result.expectations() == {name: record[name] for name in ("runtime", "target", "reviewer", "reader", "coordinator")}
    assert result.target.number == 42 and result.target.pull_id == 2042
    assert result.target.gate_target.head_sha == record["target"]["head_sha"]


@pytest.mark.parametrize("operation", tuple(ROLES))
@pytest.mark.parametrize("field", ("root", "target", "reviewer", "reader", "coordinator", "payload"))
def test_request_rejects_unknown_fields_at_every_schema_level(operation, field):
    record = request_record(operation)
    (record if field == "root" else record[field])["bearer"] = "synthetic-secret"
    expected = "invalid-identity" if field == "coordinator" else "invalid-schema"
    with pytest.raises(workflow.WorkflowError, match=f"^{expected}$") as error:
        workflow.parse_request(json.dumps(record).encode(), operation)
    assert "synthetic-secret" not in str(error.value)


@pytest.mark.parametrize("field", ("schema_version", "operation", "remote", "runtime", "target", "reviewer", "reader", "coordinator", "payload"))
def test_request_requires_every_common_field(field):
    record = request_record()
    del record[field]
    with pytest.raises(workflow.WorkflowError, match="^invalid-schema$"):
        workflow.parse_request(json.dumps(record).encode(), "prepare")


@pytest.mark.parametrize("raw", (b'{"operation":"prepare","operation":"publish"}', b'{"target":{"owner":"a","owner":"b"}}', b'{"n":NaN}', b'{"n":Infinity}', b'[]', b'null', b'\xff', b'{'))
def test_request_rejects_duplicate_nonfinite_or_invalid_json(raw):
    with pytest.raises(workflow.WorkflowError):
        workflow.parse_request(raw, "prepare")


def test_request_size_limit_is_enforced_at_exact_boundary():
    raw = json.dumps(request_record()).encode()
    assert workflow.parse_request(raw + b" " * (32768 - len(raw)), "prepare").operation == "prepare"
    with pytest.raises(workflow.WorkflowError, match="^request-too-large$"):
        workflow.parse_request(raw + b" " * (32769 - len(raw)), "prepare")


@pytest.mark.parametrize("field,value", [
    ("runtime", []), ("runtime", {}), ("runtime", True), ("runtime", "mistral"),
    ("decision", []), ("decision", {}), ("decision", "pass"),
    ("author_runtime", []), ("author_runtime", {}), ("author_runtime", "claude"),
    ("author_runtime", "unknown"),
], ids=("runtime-list", "runtime-dict", "runtime-bool", "runtime-unsupported", "decision-list", "decision-dict", "decision-case", "author-list", "author-dict", "same-author", "unknown-author"))
def test_malformed_runtime_and_decision_values_have_stable_refusals(field, value):
    record = request_record()
    (record if field == "runtime" else record["payload"])[field] = value
    code = {"runtime": "invalid-runtime", "decision": "invalid-decision", "author_runtime": "invalid-author"}[field]
    with pytest.raises(workflow.WorkflowError, match=f"^{code}$"):
        workflow.parse_request(json.dumps(record).encode(), "prepare")


@pytest.mark.parametrize("group,field", [("target", "repository_id"), ("target", "pr_number"), ("target", "pr_id"), ("reviewer", "app_id"), ("reader", "app_id"), ("reader", "installation_id"), ("coordinator", "app_id"), ("coordinator", "installation_id"), ("coordinator", "bot_id")])
@pytest.mark.parametrize("value", (True, 0, -1, "1"))
def test_all_numeric_identities_require_positive_nonboolean_integers(group, field, value):
    record = request_record()
    record[group][field] = value
    with pytest.raises(workflow.WorkflowError, match="^invalid-(target|identity)$"):
        workflow.parse_request(json.dumps(record).encode(), "prepare")


@pytest.mark.parametrize("field,value", [("head_sha", "A" * 40), ("base_sha", "B" * 40), ("head_sha", "a" * 39), ("base_sha", "a" * 41), ("head_ref", "main"), ("head_ref", "feature..branch"), ("base_ref", "refs:main"), ("owner", "other/repo")])
def test_invalid_repository_refs_and_noncanonical_shas_are_refused(field, value):
    record = request_record()
    record["target"][field] = value
    with pytest.raises(workflow.WorkflowError, match="^invalid-target$"):
        workflow.parse_request(json.dumps(record).encode(), "prepare")


@pytest.mark.parametrize("group,field,value", [("reviewer", "slug", "multi-agentic-reviewer-codex"), ("coordinator", "slug", "other-coordinator"), ("coordinator", "node_id", "x"), ("coordinator", "bot_node_id", "x"), ("reader", "slug", "bad\nslug")])
def test_identity_role_mismatches_never_escape_as_foreign_exceptions(group, field, value):
    record = request_record()
    record[group][field] = value
    with pytest.raises(workflow.WorkflowError):
        workflow.parse_request(json.dumps(record).encode(), "prepare")


@pytest.mark.parametrize("operation", tuple(ROLES))
def test_request_operation_cannot_be_selected_by_payload(operation):
    record = request_record(operation)
    record["operation"] = "different"
    with pytest.raises(workflow.WorkflowError, match="^invalid-operation$"):
        workflow.parse_request(json.dumps(record).encode(), operation)


@pytest.mark.parametrize("value", ("-origin", "origin with spaces", "origin/other", "x" * 101, [], None))
def test_remote_name_cannot_supply_options_paths_or_unbounded_text(value):
    record = request_record()
    record["remote"] = value
    with pytest.raises(workflow.WorkflowError, match="^invalid-remote$"):
        workflow.parse_request(json.dumps(record).encode(), "prepare")


@pytest.mark.parametrize("operation,field,value", [("prepare", "body_file", "relative"), ("prepare", "intent_file", "/out/../intent"), ("publish", "body_sha256", "A" * 64), ("publish", "intent_sha256", []), ("observe", "prior_receipt_sha256", "0" * 63), ("observe", "prior_receipt_file", "/out//prior.json")])
def test_operation_payload_paths_and_digests_are_checked(operation, field, value):
    record = request_record(operation)
    record["payload"][field] = value
    with pytest.raises(workflow.WorkflowError):
        workflow.parse_request(json.dumps(record).encode(), operation)


def test_secret_snapshot_reads_exact_bound_without_disclosing_contents(tmp_path):
    path = private_file(tmp_path / "keys", data=b"synthetic-private-key" * 3)
    result = workflow.read_snapshot(path, limit=path.stat().st_size, secret=True)
    assert result.data == path.read_bytes()
    assert result.file_marker == toolchain._config_marker(path.stat())
    assert result.directory_marker == toolchain._config_marker(path.parent.stat())
    assert "synthetic-private-key" not in repr(result)
    with pytest.raises(toolchain.VerificationError, match="too large") as error:
        workflow.read_snapshot(path, limit=path.stat().st_size - 1, secret=True)
    assert "synthetic-private-key" not in str(error.value)


@pytest.mark.parametrize("file_mode,parent_mode", [(0o644, 0o700), (0o600, 0o755), (0o640, 0o700), (0o600, 0o750)])
def test_secret_snapshot_requires_owner_only_file_and_parent(tmp_path, file_mode, parent_mode):
    path = private_file(tmp_path / "keys")
    path.chmod(file_mode)
    path.parent.chmod(parent_mode)
    with pytest.raises(workflow.WorkflowError, match="^credential-mode$"):
        workflow.read_snapshot(path, limit=100, secret=True)


@pytest.mark.parametrize("kind", ("file-symlink", "parent-symlink", "hardlink", "directory", "fifo", "writable-file", "writable-parent"))
def test_snapshot_refuses_unsafe_filesystem_objects(tmp_path, kind):
    path = private_file(tmp_path / "safe")
    if kind == "file-symlink":
        target = path.with_name("target")
        path.rename(target)
        path.symlink_to(target)
    elif kind == "parent-symlink":
        link = tmp_path / "linked"
        link.symlink_to(path.parent, target_is_directory=True)
        path = link / path.name
    elif kind == "hardlink":
        os.link(path, path.with_name("alias"))
    elif kind == "directory":
        path.unlink()
        path.mkdir()
    elif kind == "fifo":
        path.unlink()
        os.mkfifo(path, mode=0o600)
    elif kind == "writable-file":
        path.chmod(0o660)
    else:
        path.parent.chmod(0o770)
    with pytest.raises((toolchain.VerificationError, OSError)):
        workflow.read_snapshot(path, limit=100)


def test_empty_snapshot_is_a_named_refusal(tmp_path):
    path = private_file(tmp_path / "inputs", data=b"")
    with pytest.raises(workflow.WorkflowError, match="^empty-input$"):
        workflow.read_snapshot(path, limit=100)


@pytest.mark.parametrize("changed", ("file-bytes", "file-metadata", "parent-metadata"))
def test_snapshot_rechecks_file_and_parent_metadata_after_descriptor_read(tmp_path, monkeypatch, changed):
    path = private_file(tmp_path / "inputs")
    original = toolchain._read_regular_at

    def read_then_change(*args, **kwargs):
        data = original(*args, **kwargs)
        if changed == "file-bytes":
            path.write_bytes(b"changed fixture\n")
        elif changed == "file-metadata":
            marker = path.stat()
            os.utime(path, ns=(marker.st_atime_ns, marker.st_mtime_ns + 1_000_000_000))
        else:
            (path.parent / "new-sibling").write_bytes(b"new")
        return data

    monkeypatch.setattr(toolchain, "_read_regular_at", read_then_change)
    with pytest.raises(workflow.WorkflowError, match="^input-changed$"):
        workflow.read_snapshot(path, limit=100)


@pytest.fixture
def verified_repo(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", "https://github.com/Example/project.git")
    environment = _verified_environment(repo)
    environment["AGENTIC_VERIFIED_WORKFLOW_ROOTS"] = json.dumps([environment[name] for name in ROOT_NAMES])
    _activate_verified_environment(monkeypatch, environment)
    return repo, environment


def test_workflow_revalidates_real_verified_repository_and_six_roots(verified_repo):
    repo, environment = verified_repo
    actual_repo, roots = workflow.verified_context({"--repo": str(repo)})
    assert actual_repo == repo
    assert roots == tuple(Path(environment[name]) for name in ROOT_NAMES)
    workflow.require_local(repo, parsed_request())


@pytest.mark.parametrize("changed", ("mode", "repo", "missing-roots", "malformed-roots", "reordered-roots", "missing-root"))
def test_workflow_refuses_missing_or_mismatched_verified_context(verified_repo, monkeypatch, changed):
    repo, environment = verified_repo
    values = {"--repo": str(repo)}
    if changed == "mode":
        monkeypatch.setenv("AGENTIC_VERIFIED_MODE", "0")
    elif changed == "repo":
        values["--repo"] = str(repo.parent)
    elif changed == "missing-roots":
        monkeypatch.delenv("AGENTIC_VERIFIED_WORKFLOW_ROOTS")
    elif changed == "malformed-roots":
        monkeypatch.setenv("AGENTIC_VERIFIED_WORKFLOW_ROOTS", "not-json")
    else:
        roots = json.loads(environment["AGENTIC_VERIFIED_WORKFLOW_ROOTS"])
        roots = list(reversed(roots)) if changed == "reordered-roots" else roots[:-1]
        monkeypatch.setenv("AGENTIC_VERIFIED_WORKFLOW_ROOTS", json.dumps(roots))
    with pytest.raises(workflow.WorkflowError):
        workflow.verified_context(values)


def test_workflow_detects_local_config_changed_after_verification(verified_repo):
    repo, _ = verified_repo
    _git(repo, "config", "remote.origin.url", "https://github.com/Other/project.git")
    with pytest.raises(VerifiedContextError):
        workflow.verified_context({"--repo": str(repo)})


@pytest.mark.parametrize("suffix,url", [("url", "https://github.com/Other/project.git"), ("pushurl", "https://github.com/Other/project.git"), ("url", "git@github.com:Example/project.git"), ("pushurl", "https://github.com/Example/project.git?alternate=1"), ("url", "https://example.invalid/Example/project.git")])
def test_every_remote_url_and_pushurl_must_match_requested_repository(tmp_path, monkeypatch, suffix, url):
    repo = _repository(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", "https://github.com/Example/project.git")
    _activate_verified_environment(monkeypatch, _verified_environment(repo))
    # Exercise this immediate pre-effect URL check after local configuration
    # drift; the complete entrypoint also revalidates the original binding.
    _git(repo, "config", "--add", f"remote.origin.{suffix}", url)
    with pytest.raises(workflow.WorkflowError, match="^remote-mismatch$"):
        workflow.require_local(repo, parsed_request())


def test_multiple_matching_remote_urls_are_checked_with_verified_git(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", "https://github.com/Example/project.git")
    _git(repo, "config", "--add", "remote.origin.url", "https://github.com/Example/project")
    _git(repo, "config", "--add", "remote.origin.pushurl", "https://github.com/Example/project/")
    environment = _verified_environment(repo)
    _activate_verified_environment(monkeypatch, environment)
    original = toolchain._run_bounded
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return original(command, **kwargs)

    monkeypatch.setattr(toolchain, "_run_bounded", run)
    workflow.require_local(repo, parsed_request())
    assert len(commands) == 2
    assert all(command[0] == environment["AGENTIC_GIT_EXECUTABLE"] for command in commands)
    assert [command[-1] for command in commands] == ["remote.origin.url", "remote.origin.pushurl"]
    assert all("--local" in command and "--no-includes" in command for command in commands)


def test_missing_selected_remote_is_refused(verified_repo):
    repo, _ = verified_repo
    record = request_record()
    record["remote"] = "absent"
    with pytest.raises(workflow.WorkflowError, match="^remote-unavailable$"):
        workflow.require_local(repo, workflow.parse_request(json.dumps(record).encode(), "prepare"))


def test_receipt_is_exclusive_owner_only_and_atomically_replaced(tmp_path):
    path = tmp_path / "operation"
    receipt = workflow.OperationReceipt(path, parsed_request(), DIGEST)
    try:
        initial = (path / "receipt.json").read_bytes()
        first_inode = (path / "receipt.json").stat().st_ino
        record = json.loads(initial)
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
        assert stat.S_IMODE((path / "receipt.json").stat().st_mode) == 0o600
        assert uuid.UUID(record["operation_id"]).version == 4
        assert record["request_sha256"] == DIGEST
        assert record["phase"] == "reserved" and record["effect"] == "refused"
        assert record["reader_cleanup"] == record["writer_cleanup"] == "not-attempted"
        with pytest.raises(FileExistsError):
            workflow.OperationReceipt(path, parsed_request(), DIGEST)
        assert (path / "receipt.json").read_bytes() == initial
        receipt.persist(phase="before-mutation", effect="attempted")
        final = json.loads((path / "receipt.json").read_bytes())
        assert final["operation_id"] == record["operation_id"]
        assert final["created_at"] == record["created_at"]
        assert final["phase"] == "before-mutation" and final["effect"] == "attempted"
        assert (path / "receipt.json").stat().st_ino != first_inode
        assert not list(path.glob(".receipt-*"))
    finally:
        receipt.close()


def test_receipt_reservation_and_updates_are_fsynced_in_dependency_order(tmp_path, monkeypatch):
    path = tmp_path / "operation"
    original_fsync, original_replace = os.fsync, os.replace
    events = []

    def sync(descriptor):
        marker = os.fstat(descriptor)
        events.append(("sync", marker.st_dev, marker.st_ino, stat.S_ISDIR(marker.st_mode)))
        return original_fsync(descriptor)

    def replace(*args, **kwargs):
        events.append(("replace",))
        return original_replace(*args, **kwargs)

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(os, "replace", replace)
    receipt = workflow.OperationReceipt(path, parsed_request(), DIGEST)
    try:
        parent = tmp_path.stat()
        assert events[0] == ("sync", parent.st_dev, parent.st_ino, True), "new operation directory must be durable before receipt publication"
        replace_index = events.index(("replace",))
        assert events[replace_index - 1][0] == "sync" and events[replace_index - 1][3] is False
        directory = path.stat()
        assert events[replace_index + 1] == ("sync", directory.st_dev, directory.st_ino, True)
        assert json.loads((path / "receipt.json").read_bytes())["operation_id"] == receipt.record["operation_id"]
    finally:
        receipt.close()


@pytest.mark.parametrize("kind", ("existing-file", "existing-directory", "leaf-symlink", "parent-symlink", "unsafe-parent"))
def test_receipt_never_reuses_or_follows_unsafe_output_paths(tmp_path, kind):
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    path = root / "operation"
    if kind == "existing-file":
        path.write_bytes(b"keep")
    elif kind == "existing-directory":
        path.mkdir()
        (path / "keep").write_bytes(b"keep")
    elif kind == "leaf-symlink":
        target = tmp_path / "target"
        target.mkdir()
        path.symlink_to(target, target_is_directory=True)
    elif kind == "parent-symlink":
        linked = tmp_path / "linked"
        linked.symlink_to(root, target_is_directory=True)
        path = linked / "operation"
    else:
        root.chmod(0o770)
    with pytest.raises((FileExistsError, toolchain.VerificationError)):
        workflow.OperationReceipt(path, parsed_request(), DIGEST)
    assert not (root / "operation/receipt.json").exists()


@pytest.mark.parametrize("changed", ("bytes", "metadata", "inode", "hardlink", "symlink", "root-replacement", "root-mode"))
def test_receipt_detects_prior_state_or_root_tampering_before_replacing(tmp_path, changed):
    path = tmp_path / "operation"
    receipt = workflow.OperationReceipt(path, parsed_request(), DIGEST)
    current = path / "receipt.json"
    before = current.read_bytes()
    try:
        if changed == "bytes":
            current.write_bytes(b'{"forged":true}\n')
        elif changed == "metadata":
            marker = current.stat()
            os.utime(current, ns=(marker.st_atime_ns, marker.st_mtime_ns + 1_000_000_000))
        elif changed == "inode":
            replacement = path / "replacement"
            replacement.write_bytes(before)
            replacement.chmod(0o600)
            replacement.replace(current)
        elif changed == "hardlink":
            os.link(current, path / "alias")
        elif changed == "symlink":
            current.rename(path / "original")
            current.symlink_to(path / "original")
        elif changed == "root-replacement":
            path.rename(tmp_path / "old-operation")
            path.mkdir(mode=0o700)
            current.write_bytes(before)
            current.chmod(0o600)
        else:
            path.chmod(0o750)
        unchanged = current.read_bytes()
        with pytest.raises((workflow.WorkflowError, toolchain.VerificationError, OSError)):
            receipt.persist(phase="must-not-publish")
        assert current.read_bytes() == unchanged
        assert b"must-not-publish" not in current.read_bytes()
    finally:
        receipt.close()


def test_receipt_completes_partial_writes_before_atomic_publication(tmp_path, monkeypatch):
    original = os.write
    calls = []

    def short_write(descriptor, data):
        calls.append(len(data))
        return original(descriptor, data[:17])

    monkeypatch.setattr(os, "write", short_write)
    receipt = workflow.OperationReceipt(tmp_path / "operation", parsed_request(), DIGEST)
    try:
        on_disk = json.loads((receipt.path / "receipt.json").read_bytes())
        assert on_disk == receipt.record
        assert len(calls) > 10 and calls[-1] <= 17
    finally:
        receipt.close()


def test_receipt_zero_write_preserves_previous_durable_state(tmp_path, monkeypatch):
    receipt = workflow.OperationReceipt(tmp_path / "operation", parsed_request(), DIGEST)
    before = (receipt.path / "receipt.json").read_bytes()
    monkeypatch.setattr(os, "write", lambda descriptor, data: 0)
    try:
        with pytest.raises(workflow.WorkflowError, match="^receipt-short-write$"):
            receipt.persist(phase="must-not-publish")
        assert (receipt.path / "receipt.json").read_bytes() == before
        assert receipt.path.is_dir()
    finally:
        receipt.close()


def test_receipt_parent_fsync_failure_prevents_initial_publication(tmp_path, monkeypatch):
    original = os.fsync
    parent_identity = (tmp_path.stat().st_dev, tmp_path.stat().st_ino)

    def fail_parent(descriptor):
        marker = os.fstat(descriptor)
        if (marker.st_dev, marker.st_ino) == parent_identity:
            raise OSError(errno.EIO, "injected parent sync failure")
        return original(descriptor)

    monkeypatch.setattr(os, "fsync", fail_parent)
    path = tmp_path / "operation"
    with pytest.raises(OSError, match="injected parent sync failure"):
        workflow.OperationReceipt(path, parsed_request(), DIGEST)
    assert path.is_dir()
    assert not (path / "receipt.json").exists()
    with pytest.raises(FileExistsError):
        workflow.OperationReceipt(path, parsed_request(), DIGEST)


@pytest.mark.parametrize("failure", ("file-fsync", "replace", "directory-fsync"))
def test_receipt_io_failure_never_reports_success_or_removes_receipt(tmp_path, monkeypatch, failure):
    receipt = workflow.OperationReceipt(tmp_path / "operation", parsed_request(), DIGEST)
    path = receipt.path / "receipt.json"
    before = path.read_bytes()
    original_sync = os.fsync
    replace_calls = []
    original_replace = os.replace

    def sync(descriptor):
        directory = stat.S_ISDIR(os.fstat(descriptor).st_mode)
        if (failure == "file-fsync" and not directory) or (failure == "directory-fsync" and directory):
            raise OSError(errno.EIO, "injected sync failure")
        return original_sync(descriptor)

    def replace(*args, **kwargs):
        replace_calls.append(args)
        if failure == "replace":
            raise OSError(errno.EIO, "injected replacement failure")
        return original_replace(*args, **kwargs)

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(os, "replace", replace)
    try:
        with pytest.raises(OSError, match="injected"):
            receipt.persist(phase="after-effect", effect="uncertain")
        assert path.is_file() and receipt.path.is_dir()
        if failure == "directory-fsync":
            assert json.loads(path.read_bytes())["effect"] == "uncertain"
            assert len(replace_calls) == 1
        else:
            assert path.read_bytes() == before
            assert len(replace_calls) == (1 if failure == "replace" else 0)
    finally:
        receipt.close()


def test_oversized_receipt_is_refused_before_any_replacement(tmp_path):
    receipt = workflow.OperationReceipt(tmp_path / "operation", parsed_request(), DIGEST)
    before = (receipt.path / "receipt.json").read_bytes()
    try:
        with pytest.raises(workflow.WorkflowError, match="^receipt-too-large$"):
            receipt.persist(error_code="x" * 65536)
        assert (receipt.path / "receipt.json").read_bytes() == before
    finally:
        receipt.close()


def rewrite_request(case):
    data = json.dumps(case.record, sort_keys=True).encode()
    case.request_path.write_bytes(data)
    case.request_path.chmod(0o600)
    case.values["--request-sha256"] = hashlib.sha256(data).hexdigest()


def workflow_case(tmp_path, monkeypatch, pem, *, runtime="codex", operation="prepare", prior_operation="publish"):
    purpose = "preflight" if operation == "prepare" else "observe-" + ("publication" if prior_operation == "publish" else "integration")
    peer = read_fixtures.SyntheticWorkflowGitHub(pem, runtime=runtime, purpose=purpose)
    repo = _repository(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", "https://github.com/fixture/repository.git")
    roots = {name: tmp_path / name for name in ("inputs", "artifacts", "keys", "receipts")}
    for path in roots.values():
        path.mkdir(mode=0o700)
    record = request_record(operation, root=roots["artifacts"], runtime=runtime)
    target = asdict(read_fixtures.target())
    for old, new in (("number", "pr_number"), ("pull_id", "pr_id"), ("pull_node_id", "pr_node_id")):
        target[new] = target.pop(old)
    record.update(target=target, coordinator=asdict(read_fixtures.coordinator()))
    record["reviewer"] = {"app_id": 11, "node_id": "reviewer-node", "slug": canonical.RUNTIME_APP_SLUGS[runtime]}
    record["reader"] = {"app_id": 12, "node_id": "read-node", "slug": "reader-app", "installation_id": 13}
    if operation == "prepare":
        record["payload"]["author_runtime"] = "claude" if runtime == "codex" else "codex"
    request_path = roots["inputs"] / "request.json"
    values = {"operation": operation, "--repo": str(repo), "--request-file": str(request_path),
              "--request-sha256": DIGEST, "--receipt": str(roots["receipts"] / "operation")}
    key_paths = []
    for role in ROLES[operation]:
        key_path = private_file(roots["keys"], role + ".pem", pem)
        key_paths.append(key_path)
        values[f"--{role}-key-file"] = str(key_path)
    case = SimpleNamespace(peer=peer, repo=repo, record=record, values=values, roots=roots,
                           request_path=request_path, key_paths=key_paths, prior=None)
    if operation == "observe":
        prior_record = {**record, "operation": prior_operation, "payload": request_record(prior_operation, root=roots["artifacts"])["payload"]}
        prior_request = workflow.parse_request(json.dumps(prior_record).encode(), prior_operation)
        prior = workflow.OperationReceipt(roots["receipts"] / "prior", prior_request, "e" * 64)
        changes = {"phase": "uncertain-effect", "effect": "uncertain", "reader_cleanup": "completed", "writer_cleanup": "uncertain"}
        if prior_operation == "publish":
            changes.update(body_sha256=peer.digest, intent_sha256="f" * 64, comment_id=19)
        else:
            changes.update(reviewed_base=read_fixtures.BASE, gate_base=read_fixtures.BASE,
                           merge_sha=read_fixtures.MERGE, selected_verdict_sha256="f" * 64,
                           selected_digest_kind="normalized-selected-verdict-v1",
                           selected_carrier="https://github.com/fixture/repository/pull/7#issuecomment-19")
        prior.persist(**changes)
        prior.close()
        case.prior = prior.path / "receipt.json"
        record["payload"] = {"prior_receipt_file": str(case.prior),
                             "prior_receipt_sha256": hashlib.sha256(case.prior.read_bytes()).hexdigest()}
    rewrite_request(case)
    environment = _verified_environment(repo)
    environment["AGENTIC_VERIFIED_WORKFLOW_ROOTS"] = json.dumps([environment[name] for name in ROOT_NAMES])
    _activate_verified_environment(monkeypatch, environment)
    return case


def run_case(case):
    return workflow.run(case.values, sender=case.peer, clock=lambda: case.peer.clock,
                        monotonic=lambda: case.peer.monotonic)


def persisted_result(case, result):
    path = Path(case.values["--receipt"]) / "receipt.json"
    stored = json.loads(path.read_bytes())
    assert stored == {name: value for name, value in result.items() if name != "success"}
    serialized = json.dumps(result)
    assert "PRIVATE KEY" not in serialized and "synthetic-fixture-token" not in serialized
    return stored


def assert_read_only_session(peer):
    assert peer.closed
    assert sum(method == "POST" and path == read_fixtures.MINT for method, path, _ in peer.calls) == 1
    assert sum(method == "DELETE" and path == "/installation/token" for method, path, _ in peer.calls) == 1
    assert all(method == "GET" or (method, path) in {("POST", read_fixtures.MINT), ("DELETE", "/installation/token")} for method, path, _ in peer.calls)


@pytest.mark.parametrize("runtime", ("claude", "codex"))
@pytest.mark.parametrize("decision", ("PASS", "BLOCK"))
def test_prepare_writes_bound_canonical_outputs_after_authenticated_read_cleanup(tmp_path, monkeypatch, pem, runtime, decision):
    case = workflow_case(tmp_path, monkeypatch, pem, runtime=runtime)
    case.record["payload"]["decision"] = decision
    rewrite_request(case)
    result = run_case(case)
    assert result["success"] is True, result
    assert result["phase"] == "prepared" and result["effect"] == "confirmed"
    assert result["reader_cleanup"] == "completed" and result["writer_cleanup"] == "not-attempted"
    body_path = Path(case.record["payload"]["body_file"])
    intent_path = Path(case.record["payload"]["intent_file"])
    body, intent = body_path.read_bytes(), intent_path.read_bytes()
    verdict = canonical._verdict_fields(canonical._verdict_lines(body.decode())[0])
    assert verdict == {"decision": decision, "work_object": "fixture/repository#7",
                       "head_sha": read_fixtures.HEAD, "base_ref_name": "main", "base_sha": read_fixtures.BASE,
                       "reviewer_runtime": runtime, "author_runtime": case.record["payload"]["author_runtime"]}
    assert result["body_sha256"] == hashlib.sha256(body).hexdigest()
    assert result["intent_sha256"] == hashlib.sha256(intent).hexdigest()
    intent_record = json.loads(intent)
    assert intent_record["body_sha256"] == result["body_sha256"]
    assert intent_record["app_id"] == case.record["coordinator"]["app_id"]
    assert intent_record["head_sha"] == read_fixtures.HEAD
    assert stat.S_IMODE(body_path.stat().st_mode) == stat.S_IMODE(intent_path.stat().st_mode) == 0o600
    persisted_result(case, result)
    assert_read_only_session(case.peer)


def test_credentials_are_read_only_after_exclusive_durable_receipt(tmp_path, monkeypatch, pem):
    case = workflow_case(tmp_path, monkeypatch, pem)
    original = workflow.read_snapshot
    seen = []

    def read(path, **kwargs):
        if kwargs.get("secret"):
            record = json.loads((Path(case.values["--receipt"]) / "receipt.json").read_bytes())
            seen.append((path, record["phase"]))
            assert record["request_sha256"] == case.values["--request-sha256"]
        return original(path, **kwargs)

    monkeypatch.setattr(workflow, "read_snapshot", read)
    result = run_case(case)
    assert result["success"] is True
    assert [path for path, _ in seen[:2]] == case.key_paths
    assert all(phase == "reserved" for _, phase in seen[:2])


@pytest.mark.parametrize("problem", ("digest", "extra-role", "duplicate-keys", "key-in-repo", "key-in-input-root", "receipt-in-repo", "request-as-output", "existing-output", "output-in-repo", "malformed-runtime"))
def test_invalid_bound_inputs_refuse_before_credentials_or_http(tmp_path, monkeypatch, pem, problem):
    case = workflow_case(tmp_path, monkeypatch, pem)
    if problem == "extra-role":
        case.values["--coordinator-key-file"] = str(case.roots["keys"] / "coordinator.pem")
    elif problem == "duplicate-keys":
        case.values["--reviewer-key-file"] = case.values["--reader-key-file"]
    elif problem == "key-in-repo":
        case.values["--reader-key-file"] = str(case.repo / "key.pem")
    elif problem == "key-in-input-root":
        case.values["--reader-key-file"] = str(case.roots["inputs"] / "key.pem")
    elif problem == "receipt-in-repo":
        case.values["--receipt"] = str(case.repo / "receipt")
    elif problem == "request-as-output":
        case.record["payload"]["body_file"] = str(case.request_path)
    elif problem == "existing-output":
        Path(case.record["payload"]["body_file"]).write_bytes(b"preserve existing output")
    elif problem == "output-in-repo":
        case.record["payload"]["body_file"] = str(case.repo / "body.txt")
    elif problem == "malformed-runtime":
        case.record["runtime"] = []
    rewrite_request(case)
    if problem == "digest":
        case.values["--request-sha256"] = "0" * 64
    original = workflow.read_snapshot
    secret_reads = []

    def read(path, **kwargs):
        if kwargs.get("secret"):
            secret_reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(workflow, "read_snapshot", read)
    result = run_case(case)
    assert result["success"] is False and result["effect"] == "refused"
    assert result["error_code"]
    assert not secret_reads and not case.peer.calls
    assert not (Path(case.values["--receipt"]) / "receipt.json").exists()


def test_existing_receipt_cannot_be_reused_or_read_credentials(tmp_path, monkeypatch, pem):
    case = workflow_case(tmp_path, monkeypatch, pem)
    path = Path(case.values["--receipt"])
    path.mkdir(mode=0o700)
    (path / "receipt.json").write_bytes(b"existing operation")
    original = workflow.read_snapshot

    def read(path, **kwargs):
        assert not kwargs.get("secret"), "receipt collision must precede credential reads"
        return original(path, **kwargs)

    monkeypatch.setattr(workflow, "read_snapshot", read)
    result = run_case(case)
    assert result["success"] is False and not case.peer.calls
    assert (path / "receipt.json").read_bytes() == b"existing operation"


def test_unsafe_credential_mode_keeps_reserved_receipt_without_http(tmp_path, monkeypatch, pem):
    case = workflow_case(tmp_path, monkeypatch, pem)
    case.key_paths[0].chmod(0o644)
    result = run_case(case)
    assert result["success"] is False and result["error_code"] == "credential-mode"
    assert result["effect"] == "refused" and result["reader_cleanup"] == "not-attempted"
    assert not case.peer.calls
    persisted_result(case, result)


@pytest.mark.parametrize("changed", ("request", "key-bytes", "key-mode", "key-parent", "remote"))
def test_prepare_rechecks_bound_inputs_after_remote_preflight(tmp_path, monkeypatch, pem, changed):
    case = workflow_case(tmp_path, monkeypatch, pem)

    def mutate(method, path, data, headers):
        if method == "DELETE":
            if changed == "request":
                case.request_path.write_bytes(case.request_path.read_bytes() + b" ")
            elif changed == "key-bytes":
                case.key_paths[0].write_bytes(b"replaced synthetic key")
            elif changed == "key-mode":
                case.key_paths[0].chmod(0o644)
            elif changed == "key-parent":
                case.roots["keys"].rename(tmp_path / "old-keys")
                case.roots["keys"].mkdir(mode=0o700)
                for key in case.key_paths:
                    private_file(case.roots["keys"], key.name, pem)
            else:
                _git(case.repo, "config", "remote.origin.url", "https://github.com/other/repository.git")
        return data

    case.peer.transform = mutate
    result = run_case(case)
    assert result["success"] is False and result["effect"] == "refused", result
    assert result["reader_cleanup"] == "completed"
    assert not Path(case.record["payload"]["body_file"]).exists()
    assert not Path(case.record["payload"]["intent_file"]).exists()
    assert_read_only_session(case.peer)
    persisted_result(case, result)


def test_unrelated_sibling_creation_does_not_invalidate_stable_input_identity(tmp_path, monkeypatch, pem):
    case = workflow_case(tmp_path, monkeypatch, pem)

    def sibling(method, path, data, headers):
        if method == "DELETE":
            (case.roots["inputs"] / "sibling.txt").write_bytes(b"unrelated")
            (case.roots["keys"] / "sibling.txt").write_bytes(b"unrelated")
        return data

    case.peer.transform = sibling
    assert run_case(case)["success"] is True


def test_output_created_during_preflight_is_never_overwritten(tmp_path, monkeypatch, pem):
    case = workflow_case(tmp_path, monkeypatch, pem)
    body = Path(case.record["payload"]["body_file"])

    def collision(method, path, data, headers):
        if method == "DELETE":
            body.write_bytes(b"concurrent owner output")
        return data

    case.peer.transform = collision
    result = run_case(case)
    assert result["success"] is False and result["effect"] == "uncertain"
    assert body.read_bytes() == b"concurrent owner output"
    assert not Path(case.record["payload"]["intent_file"]).exists()
    persisted_result(case, result)


@pytest.mark.parametrize("runtime", ("claude", "codex"))
@pytest.mark.parametrize("prior_operation", ("publish", "integrate"))
@pytest.mark.parametrize("later", (False, True))
def test_observe_confirms_historical_effect_without_repeating_it(tmp_path, monkeypatch, pem, runtime, prior_operation, later):
    case = workflow_case(tmp_path, monkeypatch, pem, runtime=runtime, operation="observe", prior_operation=prior_operation)
    before = case.prior.read_bytes()
    if prior_operation == "integrate":
        case.peer.merged()
    if later:
        case.peer.base = read_fixtures.LATER
        if prior_operation == "publish":
            case.peer.pull["head"]["sha"] = read_fixtures.LATER
    result = run_case(case)
    assert result["success"] is True and result["effect"] == "confirmed", result
    assert result["tuple_current"] is (not later and prior_operation == "publish")
    assert result["writer_cleanup"] == "not-attempted"
    assert result["prior_operation_id"] == json.loads(before)["operation_id"]
    assert result["causality"] == "matching-primary-effect-does-not-identify-the-causing-invocation"
    if prior_operation == "publish":
        assert result["comment_id"] == 19 and result["body_sha256"] == case.peer.digest
    else:
        assert result["merge_sha"] == read_fixtures.MERGE
        assert result["parents"] == [read_fixtures.BASE, read_fixtures.HEAD]
    assert case.prior.read_bytes() == before
    assert_read_only_session(case.peer)
    persisted_result(case, result)


def rewrite_prior(case, change):
    prior = json.loads(case.prior.read_bytes())
    change(prior)
    case.prior.write_bytes(json.dumps(prior).encode())
    case.record["payload"]["prior_receipt_sha256"] = hashlib.sha256(case.prior.read_bytes()).hexdigest()
    rewrite_request(case)


@pytest.mark.parametrize("problem", ("digest", "unknown-field", "operation", "target", "runtime", "bad-id", "boolean-comment"))
def test_observe_refuses_unbound_prior_receipts_before_credentials_or_http(tmp_path, monkeypatch, pem, problem):
    case = workflow_case(tmp_path, monkeypatch, pem, operation="observe")
    if problem == "digest":
        case.record["payload"]["prior_receipt_sha256"] = "0" * 64
        rewrite_request(case)
    else:
        def change(prior):
            if problem == "unknown-field":
                prior["bearer"] = "must-not-use"
            elif problem == "operation":
                prior["operation"] = "prepare"
            elif problem == "target":
                prior["target"]["head_sha"] = "9" * 40
            elif problem == "runtime":
                prior["runtime"] = "claude"
            elif problem == "bad-id":
                prior["operation_id"] = "not-a-uuid"
            else:
                prior["comment_id"] = True
        rewrite_prior(case, change)
    original = workflow.read_snapshot

    def read(path, **kwargs):
        assert not kwargs.get("secret"), "prior evidence must bind before credential reads"
        return original(path, **kwargs)

    monkeypatch.setattr(workflow, "read_snapshot", read)
    result = run_case(case)
    assert result["success"] is False and result["effect"] == "refused"
    assert not case.peer.calls
    assert not (Path(case.values["--receipt"]) / "receipt.json").exists()


def test_missing_comment_id_remains_uncertain_without_discovery_or_republication(tmp_path, monkeypatch, pem):
    case = workflow_case(tmp_path, monkeypatch, pem, operation="observe")
    rewrite_prior(case, lambda prior: prior.pop("comment_id"))
    result = run_case(case)
    assert result["success"] is False and result["effect"] == "uncertain"
    assert result["reader_cleanup"] == "completed" and result["writer_cleanup"] == "not-attempted"
    assert not any("comments" in path for _, path, _ in case.peer.calls)
    assert_read_only_session(case.peer)
    persisted_result(case, result)


@pytest.mark.parametrize("problem", ("edited-comment", "different-body", "wrong-bot", "wrong-parents"))
def test_observation_mismatch_is_not_confirmed_and_never_retries(tmp_path, monkeypatch, pem, problem):
    prior_operation = "integrate" if problem == "wrong-parents" else "publish"
    case = workflow_case(tmp_path, monkeypatch, pem, operation="observe", prior_operation=prior_operation)
    if problem == "edited-comment":
        case.peer.comment["updated_at"] = "2026-10-23T01:00:00+00:00"
    elif problem == "different-body":
        case.peer.comment["body"] += " changed"
    elif problem == "wrong-bot":
        case.peer.comment["user"]["id"] = 999
    else:
        case.peer.merged()
        case.peer.parents.reverse()
    result = run_case(case)
    assert result["success"] is False and result["effect"] == "not_confirmed"
    assert result["reader_cleanup"] == "completed"
    assert_read_only_session(case.peer)
    persisted_result(case, result)


@pytest.mark.parametrize("operation", ("prepare", "observe"))
def test_cleanup_failure_is_visible_and_never_overall_success(tmp_path, monkeypatch, pem, operation):
    from agentic_task.github_app import HTTPResponse

    case = workflow_case(tmp_path, monkeypatch, pem, operation=operation)

    def fail_cleanup(method, path, response):
        if method == "DELETE":
            return HTTPResponse(500, {}, b'{}', response.url)
        return response

    case.peer.wire = fail_cleanup
    result = run_case(case)
    assert result["success"] is False and result["reader_cleanup"] == "failed"
    assert result["error_code"]
    assert result["effect"] == ("confirmed" if operation == "observe" else "refused")
    if operation == "prepare":
        assert not Path(case.record["payload"]["body_file"]).exists()
    assert_read_only_session(case.peer)
    persisted_result(case, result)


def test_standalone_help_needs_no_verified_context_or_credentials(monkeypatch, capsys):
    for name in tuple(os.environ):
        if name.startswith("AGENTIC_"):
            monkeypatch.delenv(name)
    assert workflow.main(["--help"]) == 0
    output = capsys.readouterr().out
    assert "prepare,publish,integrate,observe" in output
    assert "PRIVATE KEY" not in output


class WorkflowGitHub:
    """Route actual signed requests to closed offline reader/writer peers.

    The gate peer serves primary API responses only. Production code discovers
    the carrier, runs all gate phases and decides whether a write is allowed.
    """

    def __init__(self, pem, *, runtime, operation):
        self.pem, self.runtime, self.operation = pem, runtime, operation
        self.reader = (gate_fixtures.SyntheticGitHub(pem) if operation == "integrate"
                       else read_fixtures.SyntheticWorkflowGitHub(pem, runtime=runtime))
        if operation == "integrate":
            for history in self.reader.histories:
                for comment in history:
                    author = "codex" if runtime == "claude" else "claude"
                    comment["body"] = (f"VERDICT PASS fixture/repository#7 head={read_fixtures.HEAD} "
                                       f"baseRefName=main base={read_fixtures.BASE} reviewer={runtime} author={author}")
            def fix_runtime(method, path, body, data, headers):
                if path == "/app" and data.get("id") == 11:
                    data["slug"] = canonical.RUNTIME_APP_SLUGS[runtime]
            self.reader.mutate = fix_runtime
        self.clock, self.monotonic = self.reader.clock, self.reader.monotonic
        self.calls, self.errors, self.close_count = [], [], 0
        self.writer_transform = lambda method, path, data: data
        self.writer_wire = lambda method, path, response: response
        self.reader_wire = lambda method, path, response: response
        self.before_call = lambda role, method, path, body: None
        self.repository = deepcopy(self.reader.repository)
        self.pull = {"id": 202, "node_id": "pull-node", "number": 7, "state": "open", "merged": False,
                     "draft": False, "mergeable": True, "mergeable_state": "clean", "merge_commit_sha": None,
                     "merged_by": None, "head": {"ref": "feature", "sha": read_fixtures.HEAD,
                                                "repo": deepcopy(self.repository)},
                     "base": {"ref": "main", "sha": read_fixtures.BASE, "repo": deepcopy(self.repository)}}
        self.base = read_fixtures.BASE
        self.parents = [read_fixtures.BASE, read_fixtures.HEAD]
        self.artifact = None

    def close(self):
        self.close_count += 1

    def __call__(self, method, url, headers, raw, timeout, limit):
        import jwt
        from cryptography.hazmat.primitives import serialization
        from agentic_task.github_app import HTTPResponse, OPERATOR_COMMENT_PERMISSIONS, PULL_INTEGRATION_PERMISSIONS

        try:
            assert url.startswith("https://api.github.com/") and 0 < timeout <= 15
            parsed = urlsplit(url)
            path = parsed.path + (("?" + parsed.query) if parsed.query else "")
            body = json.loads(raw) if raw is not None else None
            bearer = headers["Authorization"].removeprefix("Bearer ")
            if path.startswith("/app"):
                decoded = jwt.decode(bearer, serialization.load_pem_private_key(self.pem, None).public_key(),
                                     algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
                assert decoded["iss"] in {"11", "12", "20"}
                writer = decoded["iss"] == "20"
                assert decoded["exp"] - decoded["iat"] == (600 if writer else 360)
            else:
                assert bearer in {"synthetic-fixture-token", "synthetic-coordinator-token"}
                writer = bearer == "synthetic-coordinator-token"
            role = "writer" if writer else "reader"
            assert limit == (262144 if writer and method == "DELETE" else 1048576)
            self.calls.append((role, method, path, deepcopy(body)))
            self.before_call(role, method, path, body)
            if not writer:
                response = self.reader(method, url, headers, raw, timeout, limit)
                return self.reader_wire(method, path, response)
            expected_version = "2022-11-28" if path == read_fixtures.PULL and self.pull["merged"] else "2026-03-10"
            assert headers["X-GitHub-Api-Version"] == expected_version
            app = {"id": 20, "node_id": "coordinator-node", "slug": "multi-agentic-coordinator"}
            status = 200
            if (method, path) == ("GET", "/app"):
                data = app
            elif (method, path) == ("GET", "/app/installations/21"):
                data = {"id": 21, "app_id": 20, "app_slug": app["slug"], "suspended_at": None}
            elif (method, path) == ("POST", "/app/installations/21/access_tokens"):
                permissions = PULL_INTEGRATION_PERMISSIONS if self.operation == "integrate" else OPERATOR_COMMENT_PERMISSIONS
                assert body == {"repository_ids": [101], "permissions": dict(permissions)}
                data = {"token": "synthetic-coordinator-token", "expires_at": datetime.fromtimestamp(self.clock + 3600, timezone.utc).isoformat(),
                        "permissions": dict(permissions), "repositories": [deepcopy(self.repository)], "repository_selection": "selected"}
            elif (method, path) == ("GET", "/users/multi-agentic-coordinator%5Bbot%5D"):
                data = read_fixtures.actor()
            elif (method, path) == ("GET", read_fixtures.PREFIX):
                data = deepcopy(self.repository)
            elif (method, path) == ("GET", read_fixtures.PULL):
                data = deepcopy(self.pull)
            elif (method, path) == ("GET", read_fixtures.PREFIX + "/git/ref/heads/main"):
                data = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.base}}
            elif (method, path) == ("POST", read_fixtures.PREFIX + "/issues/7/comments"):
                assert self.operation == "publish" and set(body) == {"body"} and self.artifact is None
                self.artifact = {"id": 19, "node_id": "COMMENT_19", "body": body["body"],
                                 "url": "https://api.github.com" + read_fixtures.COMMENT,
                                 "html_url": "https://github.com/fixture/repository/pull/7#issuecomment-19",
                                 "issue_url": "https://api.github.com" + read_fixtures.PREFIX + "/issues/7",
                                 "created_at": read_fixtures.STAMP, "updated_at": read_fixtures.STAMP,
                                 "user": read_fixtures.actor(), "performed_via_github_app": app}
                data = deepcopy(self.artifact)
            elif (method, path) == ("GET", read_fixtures.COMMENT):
                assert self.artifact is not None
                data = deepcopy(self.artifact)
            elif (method, path) == ("PUT", read_fixtures.PULL + "/merge"):
                assert self.operation == "integrate" and self.pull["merged"] is False
                assert body["sha"] == read_fixtures.HEAD and body["merge_method"] == "merge"
                self.pull.update(state="closed", merged=True, merge_commit_sha=read_fixtures.MERGE, merged_by=read_fixtures.actor())
                self.pull["base"]["sha"] = self.base = read_fixtures.MERGE
                data = {"merged": True, "sha": read_fixtures.MERGE}
            elif (method, path) == ("GET", read_fixtures.PREFIX + "/git/commits/" + read_fixtures.MERGE):
                data = {"sha": read_fixtures.MERGE, "parents": [{"sha": value} for value in self.parents]}
            elif (method, path) == ("DELETE", "/installation/token"):
                status, data = 204, None
            else:
                raise AssertionError("unexpected coordinator route " + method + " " + path)
            data = self.writer_transform(method, path, data)
            response = HTTPResponse(status, {}, b"" if status == 204 else json.dumps(data).encode(), url)
            return self.writer_wire(method, path, response)
        except AssertionError as error:
            self.errors.append(str(error))
            raise


def writing_case(tmp_path, monkeypatch, pem, *, operation, runtime="codex"):
    case = workflow_case(tmp_path, monkeypatch, pem, runtime=runtime)
    if operation == "publish":
        prepared = run_case(case)
        assert prepared["success"] is True, prepared
        case.record["payload"] = {"body_file": case.record["payload"]["body_file"], "body_sha256": prepared["body_sha256"],
                                  "intent_file": case.record["payload"]["intent_file"], "intent_sha256": prepared["intent_sha256"]}
    else:
        case.record["payload"] = {}
    case.record["operation"] = case.values["operation"] = operation
    case.values["--receipt"] = str(case.roots["receipts"] / operation)
    case.values["--coordinator-key-file"] = str(private_file(case.roots["keys"], "coordinator.pem", pem))
    case.peer = WorkflowGitHub(pem, runtime=runtime, operation=operation)
    rewrite_request(case)
    return case


def write_calls(peer):
    return [call for call in peer.calls if call[0] == "writer" and (call[1] == "PUT" or call[2].endswith("/comments"))]


@pytest.mark.parametrize("operation", ("publish", "integrate"))
@pytest.mark.parametrize("runtime", ("claude", "codex"))
def test_actual_publication_and_canonical_gate_integrate_once_in_both_directions(tmp_path, monkeypatch, pem, operation, runtime):
    case = writing_case(tmp_path, monkeypatch, pem, operation=operation, runtime=runtime)
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is True, result
    assert result["effect"] == "confirmed" and result["reader_cleanup"] == result["writer_cleanup"] == "completed"
    assert len(write_calls(case.peer)) == 1
    reader_cleanup = next(i for i, call in enumerate(case.peer.calls) if call[:3] == ("reader", "DELETE", "/installation/token"))
    writer_mint = next(i for i, call in enumerate(case.peer.calls) if call[:3] == ("writer", "POST", "/app/installations/21/access_tokens"))
    assert reader_cleanup < writer_mint
    assert case.peer.calls[-1][:3] == ("writer", "DELETE", "/installation/token")
    if operation == "publish":
        assert result["comment_id"] == 19 and result["tuple_current"] is True
    else:
        assert case.peer.reader.comment_phase == 3
        assert result["merge_sha"] == read_fixtures.MERGE and result["parents"] == [read_fixtures.BASE, read_fixtures.HEAD]
        assert result["selected_carrier"].endswith("#issuecomment-10")
        assert result["selected_digest_kind"] == "normalized-selected-verdict-v1"
    persisted_result(case, result)
    calls_before, receipt_before = list(case.peer.calls), (Path(case.values["--receipt"]) / "receipt.json").read_bytes()
    repeated = run_case(case)
    assert repeated["success"] is False and repeated["effect"] == "refused"
    assert case.peer.calls == calls_before
    assert (Path(case.values["--receipt"]) / "receipt.json").read_bytes() == receipt_before


@pytest.mark.parametrize("problem", ("failed-ci", "later-block", "moved-head", "different-reviewed-base", "reader-cleanup"))
def test_real_merge_gate_refusal_never_authenticates_coordinator(tmp_path, monkeypatch, pem, problem):
    from agentic_task.github_app import HTTPResponse

    case = writing_case(tmp_path, monkeypatch, pem, operation="integrate")
    if problem == "failed-ci":
        case.peer.reader.rollup_pages[0][0]["conclusion"] = "FAILURE"
        case.peer.reader.run_pages[0][0]["conclusion"] = "failure"
    elif problem == "later-block":
        blocker = gate_fixtures.comment(11, decision="BLOCK")
        blocker["created_at"] = blocker["updated_at"] = datetime.fromtimestamp(read_fixtures.NOW - 10, timezone.utc).isoformat()
        for history in case.peer.reader.histories:
            history.append(deepcopy(blocker))
    elif problem == "moved-head":
        case.record["target"]["head_sha"] = "9" * 40
        rewrite_request(case)
    elif problem == "different-reviewed-base":
        case.record["target"]["base_sha"] = "9" * 40
        rewrite_request(case)
    else:
        case.peer.reader_wire = lambda method, path, response: HTTPResponse(403, {}, b'{}', response.url) if method == "DELETE" else response
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is False and result["effect"] == "refused", result
    assert result["writer_cleanup"] == "not-attempted"
    assert not any(role == "writer" for role, _, _, _ in case.peer.calls)
    assert not write_calls(case.peer)
    assert result["reader_cleanup"] == ("failed" if problem == "reader-cleanup" else "completed")
    if problem == "different-reviewed-base":
        assert result["error_code"] == "gate-tuple-mismatch"
    persisted_result(case, result)


@pytest.mark.parametrize("operation", ("publish", "integrate"))
@pytest.mark.parametrize("problem", ("moved-writer-base", "wrong-writer-app"))
def test_writer_rechecks_target_and_identity_after_reader_authorization(tmp_path, monkeypatch, pem, operation, problem):
    case = writing_case(tmp_path, monkeypatch, pem, operation=operation)
    if problem == "moved-writer-base":
        case.peer.base = "9" * 40
    else:
        def wrong_app(method, path, data):
            if path == "/app":
                data["id"] = 999
            return data
        case.peer.writer_transform = wrong_app
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is False and result["effect"] == "refused"
    assert result["reader_cleanup"] == "completed"
    assert not write_calls(case.peer)
    if problem == "wrong-writer-app":
        assert result["writer_cleanup"] == "not-attempted"
        assert not any(call[:3] == ("writer", "POST", "/app/installations/21/access_tokens") for call in case.peer.calls)
    else:
        assert result["writer_cleanup"] == "completed"
    persisted_result(case, result)


@pytest.mark.parametrize("problem", ("body-digest", "verdict-tuple", "self-review", "intent-target"))
def test_publish_rejects_invalid_durable_body_and_intent_before_http(tmp_path, monkeypatch, pem, problem):
    case = writing_case(tmp_path, monkeypatch, pem, operation="publish")
    body_path, intent_path = Path(case.record["payload"]["body_file"]), Path(case.record["payload"]["intent_file"])
    if problem == "body-digest":
        body_path.write_bytes(body_path.read_bytes() + b"extra")
    elif problem in {"verdict-tuple", "self-review"}:
        text = body_path.read_text()
        text = text.replace(read_fixtures.HEAD, "9" * 40) if problem == "verdict-tuple" else text.replace("author=claude", "author=codex")
        body_path.write_text(text)
        case.record["payload"]["body_sha256"] = hashlib.sha256(body_path.read_bytes()).hexdigest()
    else:
        intent = json.loads(intent_path.read_bytes())
        intent["installation_id"] = 999
        intent_path.write_text(json.dumps(intent))
        case.record["payload"]["intent_sha256"] = hashlib.sha256(intent_path.read_bytes()).hexdigest()
    rewrite_request(case)
    result = run_case(case)
    assert result["success"] is False and result["effect"] == "refused"
    assert not case.peer.calls
    assert not (Path(case.values["--receipt"]) / "receipt.json").exists()


@pytest.mark.parametrize("operation", ("publish", "integrate"))
def test_lost_write_response_is_uncertain_and_never_retried(tmp_path, monkeypatch, pem, operation):
    case = writing_case(tmp_path, monkeypatch, pem, operation=operation)

    def lose_response(method, path, response):
        if method == "PUT" or (method == "POST" and path.endswith("/comments")):
            raise TimeoutError("synthetic-coordinator-token must not escape")
        return response

    case.peer.writer_wire = lose_response
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is False and result["effect"] == "uncertain"
    assert result["writer_cleanup"] == "completed"
    assert len(write_calls(case.peer)) == 1
    persisted_result(case, result)
    before = list(case.peer.calls)
    assert run_case(case)["success"] is False
    assert case.peer.calls == before


def test_edited_publication_readback_is_not_a_canonical_carrier(tmp_path, monkeypatch, pem):
    case = writing_case(tmp_path, monkeypatch, pem, operation="publish")

    def edited(method, path, data):
        if method == "GET" and path == read_fixtures.COMMENT:
            data["updated_at"] = "2026-10-23T01:00:00Z"
        return data

    case.peer.writer_transform = edited
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is False and result["effect"] == "uncertain"
    assert result["comment_id"] == 19 and result["writer_cleanup"] == "completed"
    assert len(write_calls(case.peer)) == 1
    persisted_result(case, result)


def test_merge_with_wrong_ordered_parents_is_uncertain(tmp_path, monkeypatch, pem):
    case = writing_case(tmp_path, monkeypatch, pem, operation="integrate")
    case.peer.parents.reverse()
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is False and result["effect"] == "uncertain"
    assert result["writer_cleanup"] == "completed" and len(write_calls(case.peer)) == 1
    persisted_result(case, result)


@pytest.mark.parametrize("operation", ("publish", "integrate"))
@pytest.mark.parametrize("status,cleanup", ((403, "failed"), (500, "uncertain")))
def test_confirmed_effect_with_failed_writer_cleanup_is_not_success(tmp_path, monkeypatch, pem, operation, status, cleanup):
    from agentic_task.github_app import HTTPResponse

    case = writing_case(tmp_path, monkeypatch, pem, operation=operation)
    case.peer.writer_wire = lambda method, path, response: HTTPResponse(status, {}, b'{}', response.url) if method == "DELETE" else response
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is False and result["effect"] == "confirmed"
    assert result["reader_cleanup"] == "completed" and result["writer_cleanup"] == cleanup
    assert result["error_code"] == "writer-cleanup-unconfirmed"
    assert len(write_calls(case.peer)) == 1
    assert sum(call[:3] == ("writer", "DELETE", "/installation/token") for call in case.peer.calls) == 1
    persisted_result(case, result)


@pytest.mark.parametrize("operation", ("publish", "integrate"))
def test_single_mutation_is_preceded_by_durable_intent(tmp_path, monkeypatch, pem, operation):
    case = writing_case(tmp_path, monkeypatch, pem, operation=operation)
    seen = []

    def inspect(role, method, path, body):
        if role == "writer" and (method == "PUT" or method == "POST" and path.endswith("/comments")):
            record = json.loads((Path(case.values["--receipt"]) / "receipt.json").read_bytes())
            seen.append(record)
            assert record["effect"] == "attempted"
            assert record["phase"] == ("publication-intent" if operation == "publish" else "integration-intent")
            assert record["reader_cleanup"] == "completed"

    case.peer.before_call = inspect
    result = run_case(case)
    assert result["success"] is True, result
    assert len(seen) == 1 and not case.peer.errors


@pytest.mark.parametrize("operation", ("publish", "integrate"))
def test_receipt_failure_after_effect_preserves_uncertainty_and_attempts_cleanup(tmp_path, monkeypatch, pem, operation):
    case = writing_case(tmp_path, monkeypatch, pem, operation=operation)
    original_sync = os.fsync

    def fail_after_effect(descriptor):
        if write_calls(case.peer):
            raise OSError(errno.EIO, "injected receipt sync failure after remote effect")
        return original_sync(descriptor)

    monkeypatch.setattr(os, "fsync", fail_after_effect)
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is False and result["effect"] == "uncertain"
    assert result["error_code"] == "receipt-persistence-failed"
    assert len(write_calls(case.peer)) == 1
    assert case.peer.calls[-1][:3] == ("writer", "DELETE", "/installation/token")
    assert (Path(case.values["--receipt"]) / "receipt.json").is_file()


def test_default_integration_clock_is_sampled_by_real_gate_after_evidence(tmp_path, monkeypatch, pem):
    import time

    case = writing_case(tmp_path, monkeypatch, pem, operation="integrate")
    case.peer.clock = time.time()
    previous_mutate = case.peer.reader.mutate

    def current_expiry(method, path, body, data, headers):
        previous_mutate(method, path, body, data, headers)
        if path == read_fixtures.MINT:
            data["expires_at"] = datetime.fromtimestamp(time.time() + 3600, timezone.utc).isoformat()

    case.peer.reader.mutate = current_expiry
    original = canonical.merge_gate_reading
    evaluation_times = []

    def evaluate(verdict, snapshot, now=None, **kwargs):
        evaluation_times.append(now)
        return original(verdict, snapshot, now=now, **kwargs)

    monkeypatch.setattr(canonical, "merge_gate_reading", evaluate)
    result = workflow.run(case.values, sender=case.peer)
    assert not case.peer.errors
    assert result["success"] is True, result
    assert evaluation_times == [None]


@pytest.mark.parametrize("alias", ("exact-key", "key-directory"))
def test_request_credential_overlap_is_refused_before_any_file_read(tmp_path, monkeypatch, pem, alias):
    case = workflow_case(tmp_path, monkeypatch, pem)
    if alias == "exact-key":
        case.values["--request-file"] = case.values["--reader-key-file"]
        case.values["--request-sha256"] = hashlib.sha256(pem).hexdigest()
    else:
        data = json.dumps(case.record).encode()
        path = private_file(case.roots["keys"], "request.json", data)
        case.values["--request-file"] = str(path)
        case.values["--request-sha256"] = hashlib.sha256(data).hexdigest()
    original = workflow.read_snapshot
    reads = []

    def read(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(workflow, "read_snapshot", read)
    result = run_case(case)
    assert result["success"] is False and result["effect"] == "refused"
    assert not reads and not case.peer.calls


@pytest.mark.parametrize("operation", ("publish", "integrate"))
def test_one_shot_post_effect_fsync_failure_cannot_be_promoted_by_cleanup(tmp_path, monkeypatch, pem, operation):
    case = writing_case(tmp_path, monkeypatch, pem, operation=operation)
    original_sync = os.fsync
    failed, later_syncs = [], []

    def fail_once_after_effect(descriptor):
        if write_calls(case.peer) and not failed:
            failed.append(True)
            raise OSError(errno.EIO, "one-shot post-effect fsync failure")
        result = original_sync(descriptor)
        if failed:
            later_syncs.append(descriptor)
        return result

    monkeypatch.setattr(os, "fsync", fail_once_after_effect)
    result = run_case(case)
    assert not case.peer.errors
    assert failed == [True] and later_syncs
    assert result["success"] is False and result["effect"] == "uncertain", result
    assert result["error_code"] == "receipt-persistence-failed"
    assert result["writer_cleanup"] == "completed"
    assert len(write_calls(case.peer)) == 1
    persisted_result(case, result)
    before = list(case.peer.calls)
    assert run_case(case)["success"] is False
    assert case.peer.calls == before


@pytest.mark.parametrize("runtime", ("claude", "codex"))
def test_wrong_authenticated_reviewer_refuses_before_any_token_mint(tmp_path, monkeypatch, pem, runtime):
    case = workflow_case(tmp_path, monkeypatch, pem, runtime=runtime)

    def wrong_identity(method, path, data, headers):
        if path == "/app" and data.get("id") == 11:
            data["id"] = 999
        return data

    case.peer.transform = wrong_identity
    result = run_case(case)
    assert result["success"] is False and result["effect"] == "refused"
    assert result["reader_cleanup"] == "not-attempted"
    assert not any(method == "POST" for method, _, _ in case.peer.calls)
    assert case.peer.closed
    assert not Path(case.record["payload"]["body_file"]).exists()
    persisted_result(case, result)


@pytest.mark.parametrize("kind", ("float", "boolean"))
def test_prior_identity_types_must_match_without_numeric_coercion(tmp_path, monkeypatch, pem, kind):
    case = workflow_case(tmp_path, monkeypatch, pem, operation="observe")
    if kind == "float":
        rewrite_prior(case, lambda prior: prior["reviewer"].update(app_id=11.0))
    else:
        case.record["reader"]["installation_id"] = 1
        rewrite_prior(case, lambda prior: prior["reader"].update(installation_id=True))
    result = run_case(case)
    assert not case.peer.calls
    assert result["success"] is False and result["error_code"] == "prior-tuple-mismatch"
    assert not (Path(case.values["--receipt"]) / "receipt.json").exists()


@pytest.mark.parametrize("kind", ("float", "boolean"))
def test_intent_identity_types_must_match_without_numeric_coercion(tmp_path, monkeypatch, pem, kind):
    case = writing_case(tmp_path, monkeypatch, pem, operation="publish")
    path = Path(case.record["payload"]["intent_file"])
    intent = json.loads(path.read_bytes())
    if kind == "float":
        intent["app_id"] = 20.0
    else:
        case.record["coordinator"]["app_id"] = 1
        intent["app_id"] = True
    path.write_text(json.dumps(intent))
    case.record["payload"]["intent_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    rewrite_request(case)
    result = run_case(case)
    assert not case.peer.calls
    assert result["success"] is False and result["error_code"] == "publication-intent-mismatch"
    assert not (Path(case.values["--receipt"]) / "receipt.json").exists()


@pytest.mark.parametrize("operation", ("publish", "integrate"))
def test_writer_refuses_second_attempt_even_when_first_response_is_lost_before_effect(tmp_path, monkeypatch, pem, operation):
    from agentic_task.github_app import OperatorCommentTransport, PullIntegrationTransport
    from agentic_task.github_integration import GitHubError

    case = writing_case(tmp_path, monkeypatch, pem, operation=operation)
    request = workflow.parse_request(case.request_path.read_bytes(), operation)
    options = {"private_key_pem": pem, "sender": case.peer, "clock": lambda: case.peer.clock}
    if operation == "publish":
        writer = OperatorCommentTransport(workflow._writer_target(request), Path(request.payload["body_file"]).read_text(), **options)
        effect = writer.publish
    else:
        writer = PullIntegrationTransport(workflow._writer_target(request), **options)
        def effect():
            return writer.integrate(commit_message="Verified offline fixture\n")

    def lose_request(role, method, path, body):
        if role == "writer" and (method == "PUT" or method == "POST" and path.endswith("/comments")):
            raise TimeoutError("request disposition is unknown")

    try:
        writer.open_publisher()
        case.peer.before_call = lose_request
        with pytest.raises(GitHubError):
            effect()
        calls_after_first = list(case.peer.calls)
        case.peer.before_call = lambda role, method, path, body: None
        with pytest.raises(GitHubError, match="already_attempted"):
            effect()
        assert case.peer.calls == calls_after_first
        assert len(write_calls(case.peer)) == 1
    finally:
        writer.close_publisher()
    assert not case.peer.errors


# Human-approval mode (task 0095). The principal's comment replaces only
# cross-runtime review; every other gate phase is the canonical one.

HUMAN_REF = "https://github.com/fixture/repository/pull/7#issuecomment-10"


def principal_approval(runtime, *, identifier=10, head=read_fixtures.HEAD, base=read_fixtures.BASE,
                       author=None, login="TobiasEdman", body=None):
    value = gate_fixtures.comment(identifier, author=login, body=body if body is not None else (
        f"VERDICT PASS fixture/repository#7 head={head} baseRefName=main base={base} "
        f"reviewer=human author={author or runtime}"))
    value["user"] = {"login": login, "type": "User"}
    value["performed_via_github_app"] = None
    return value


def objection(identifier, runtime):
    reviewer = "claude" if runtime == "codex" else "codex"
    value = gate_fixtures.comment(identifier, body=(
        f"VERDICT BLOCK fixture/repository#7 head={read_fixtures.HEAD} baseRefName=main "
        f"base={read_fixtures.BASE} reviewer={reviewer} author={runtime}"))
    value["created_at"] = value["updated_at"] = datetime.fromtimestamp(read_fixtures.NOW - 10, timezone.utc).isoformat()
    return value


def human_case(tmp_path, monkeypatch, pem, *, runtime="codex", history=None):
    case = writing_case(tmp_path, monkeypatch, pem, operation="integrate", runtime=runtime)
    history = [principal_approval(runtime)] if history is None else history
    # Selection, declared gates, the JIT snapshot and the full-history rescan.
    case.peer.reader.histories = [deepcopy(history) for _ in range(4)]
    case.record["payload"] = {"human_approval_ref": HUMAN_REF}
    rewrite_request(case)
    return case


def put_bodies(peer):
    return [body for role, method, _path, body in peer.calls if role == "writer" and method == "PUT"]


@pytest.mark.parametrize("runtime", ("claude", "codex"))
def test_human_approval_integrates_once_and_records_the_replaced_review(tmp_path, monkeypatch, pem, runtime):
    case = human_case(tmp_path, monkeypatch, pem, runtime=runtime)
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is True, result
    assert result["effect"] == "confirmed" and result["reader_cleanup"] == result["writer_cleanup"] == "completed"
    assert case.peer.reader.comment_phase == 4
    assert result["runtime"] == runtime and result["reviewer"]["slug"] == canonical.RUNTIME_APP_SLUGS[runtime]
    assert result["approval_mode"] == "human" and result["human_approval_ref"] == HUMAN_REF
    assert result["selected_carrier"] == HUMAN_REF and result["reviewer_runtime"] == "human"
    assert result["executing_runtime"] == runtime and result["cross_runtime_review_replaced"] is True
    assert result["human_approval_created_at"] == gate_fixtures.STAMP
    assert result["reviewed_base"] == result["gate_base"] == read_fixtures.BASE
    assert result["merge_sha"] == read_fixtures.MERGE and result["parents"] == [read_fixtures.BASE, read_fixtures.HEAD]
    [body] = put_bodies(case.peer)
    assert body["commit_message"] == (
        f"Human approval replaced cross-runtime review: {HUMAN_REF}\n\n"
        f"Executed by {runtime}; no cross-runtime review claimed.\n\n"
        f"Verified-by: authenticated human-approval gate on {read_fixtures.HEAD} against {read_fixtures.BASE}\n")
    reader_cleanup = next(i for i, call in enumerate(case.peer.calls) if call[:3] == ("reader", "DELETE", "/installation/token"))
    writer_mint = next(i for i, call in enumerate(case.peer.calls) if call[:3] == ("writer", "POST", "/app/installations/21/access_tokens"))
    assert reader_cleanup < writer_mint
    persisted_result(case, result)


def test_human_commit_message_matches_the_legacy_cli_byte_for_byte():
    verdict = {"durable_ref": HUMAN_REF, "head_sha": read_fixtures.HEAD}
    # The literal in pull_integration.integrate, which this task does not change.
    legacy = (
        f"Human approval replaced cross-runtime review: {HUMAN_REF}\n\n"
        f"Executed by claude; no cross-runtime review claimed.\n\n"
        f"Verified-by: authenticated human-approval gate on "
        f"{read_fixtures.HEAD} against {read_fixtures.BASE}\n"
    )
    assert workflow._human_commit_message(verdict, read_fixtures.BASE, "claude") == legacy
    source = Path(workflow.__file__).with_name("pull_integration.py").read_text()
    assert 'f"Human approval replaced cross-runtime review: {human_approval_ref}\\n\\n"' in source
    assert 'f"Executed by {reviewer_runtime}; no cross-runtime review claimed.\\n\\n"' in source


_PRINCIPAL_REFUSAL = "human approval must be authored directly by a trusted principal"
_AUTHOR_REFUSAL = "human-approval: approval target or author runtime mismatch"
_ONE_LINE_REFUSAL = "human approval needs exactly one canonical VERDICT line"
HUMAN_REFUSAL_REASONS = {
    "no-approval": "human approval comment is absent or ambiguous",
    "block-after-approval": "review-decision",
    "block-before-approval": "review-decision",
    "block-only-in-final-read": "review-decision",
    "approved-old-base": "tuple-unchanged",
    "moved-live-base": "tuple-unchanged",
    "edited": "durable verdict is an edited trusted carrier — refusing unknown history",
    "app-posted": _PRINCIPAL_REFUSAL,
    "non-principal": _PRINCIPAL_REFUSAL,
    "coordinator-posted": _PRINCIPAL_REFUSAL,
    "wrong-author-runtime": _AUTHOR_REFUSAL,
    "approved-other-head": _AUTHOR_REFUSAL,
    "moved-request-head": "verified-reader: pull target tuple changed",
    "two-verdict-lines": _ONE_LINE_REFUSAL,
    "hidden-block": _ONE_LINE_REFUSAL,
    "edited-trusted-history": "later BLOCK history contains an edited trusted carrier — refusing unknown history",
}


@pytest.mark.parametrize("problem", (
    "no-approval", "block-after-approval", "block-before-approval", "approved-old-base", "moved-live-base",
    "edited", "app-posted", "non-principal", "coordinator-posted", "wrong-author-runtime",
    "approved-other-head", "moved-request-head", "two-verdict-lines", "hidden-block",
    "edited-trusted-history", "block-only-in-final-read",
))
def test_human_approval_refusals_never_authenticate_coordinator(tmp_path, monkeypatch, pem, problem):
    from agentic_task import review_workflow_reads as reads

    runtime = "codex"
    approval = principal_approval(runtime)
    history = [approval]
    final_only = []
    case = human_case(tmp_path, monkeypatch, pem, runtime=runtime)
    gate_results = []
    real_gate = reads.human_approval_gate_reading

    def recorded_gate(reader, now=None):
        gate_results.append(real_gate(reader, now=now))
        return gate_results[-1]

    monkeypatch.setattr(reads, "human_approval_gate_reading", recorded_gate)
    if problem == "no-approval":
        history = [gate_fixtures.comment(11)]
    elif problem == "block-after-approval":
        history.append(objection(11, runtime))
    elif problem == "block-before-approval":
        history.insert(0, objection(9, runtime))
    elif problem == "block-only-in-final-read":
        # Posted after the JIT snapshot: only the full-history rescan sees it.
        final_only.append(objection(11, runtime))
    elif problem in {"approved-old-base", "moved-live-base"}:
        # The canonical gate reads the complete carry-forward evidence, which
        # the ordinary mode could accept; the human mode must still refuse.
        case.peer.reader.live = gate_fixtures.LIVE
        if problem == "approved-old-base":
            case.record["target"]["base_sha"] = gate_fixtures.LIVE
        real_init = reads.HumanApprovalGateReader.__init__

        def bind_fixture_to_production_reader(self, *args, **kwargs):
            real_init(self, *args, **kwargs)
            case.peer.reader.reader = self  # The peer keys its API version on this state.

        monkeypatch.setattr(reads.HumanApprovalGateReader, "__init__", bind_fixture_to_production_reader)
    elif problem == "edited":
        approval["updated_at"] = datetime.fromtimestamp(read_fixtures.NOW - 5, timezone.utc).isoformat()
    elif problem == "app-posted":
        approval["performed_via_github_app"] = {"id": 100}
    elif problem == "non-principal":
        history = [principal_approval(runtime, login="someone-else")]
    elif problem == "coordinator-posted":
        approval["user"] = {"login": "multi-agentic-coordinator[bot]", "type": "Bot"}
        approval["performed_via_github_app"] = {"id": 20}
    elif problem == "wrong-author-runtime":
        history = [principal_approval(runtime, author="claude")]
    elif problem == "approved-other-head":
        history = [principal_approval(runtime, head="9" * 40)]
    elif problem == "moved-request-head":
        case.record["target"]["head_sha"] = "9" * 40
    elif problem == "two-verdict-lines":
        line = approval["body"]
        approval["body"] = line + "\n" + line
    elif problem == "hidden-block":
        approval["body"] += "\n> " + objection(11, runtime)["body"]
    elif problem == "edited-trusted-history":
        stale = gate_fixtures.comment(5, body="An unrelated note.")
        stale["updated_at"] = datetime.fromtimestamp(read_fixtures.NOW - 5, timezone.utc).isoformat()
        history.insert(0, stale)
    case.peer.reader.histories = [deepcopy(history) for _ in range(3)] + [deepcopy(history + final_only)]
    rewrite_request(case)
    result = run_case(case)
    assert not case.peer.errors
    assert result["success"] is False and result["effect"] == "refused", result
    assert result["error_code"] == "gate-refused", result
    # Pin the refusing check, so a redundant later layer cannot mask a lost one.
    [(allowed, failures, _snapshot)] = gate_results
    assert allowed is False and failures == [HUMAN_REFUSAL_REASONS[problem]], failures
    assert result["approval_mode"] == "human" and result["human_approval_ref"] == HUMAN_REF
    assert "cross_runtime_review_replaced" not in result
    assert result["writer_cleanup"] == "not-attempted" and result["reader_cleanup"] == "completed"
    assert not any(role == "writer" for role, _, _, _ in case.peer.calls)
    persisted_result(case, result)


def test_human_base_restatement_refuses_an_allowing_gate_on_a_moved_base(tmp_path, monkeypatch, pem):
    """Defense in depth: the writer's first parent is bound to the approved base."""
    from agentic_task import review_workflow_reads as reads

    case = human_case(tmp_path, monkeypatch, pem)
    real = reads.human_approval_gate_reading

    def allowing(reader, now=None):
        allowed, failures, snapshot = real(reader, now=now)
        assert allowed is True and not failures
        return True, [], {**snapshot, "base_sha": gate_fixtures.LIVE}

    monkeypatch.setattr(reads, "human_approval_gate_reading", allowing)
    result = run_case(case)
    assert result["success"] is False and result["error_code"] == "human-approval-base-changed"
    assert not any(role == "writer" for role, _, _, _ in case.peer.calls)


def test_ordinary_integrate_never_reaches_human_approval(tmp_path, monkeypatch, pem):
    from agentic_task import review_workflow_reads as reads

    case = writing_case(tmp_path, monkeypatch, pem, operation="integrate")
    case.peer.reader.histories = [[principal_approval("codex")] for _ in range(4)]
    reached = []
    monkeypatch.setattr(reads, "human_approval_gate_reading",
                        lambda *a, **k: reached.append(True) or (True, [], {}))
    monkeypatch.setattr(reads.HumanApprovalGateReader, "__init__",
                        lambda *a, **k: reached.append(True) or None)
    result = run_case(case)
    assert not reached
    assert result["success"] is False and result["error_code"] == "gate-refused"
    assert "approval_mode" not in result and "human_approval_ref" not in result
    assert not any(role == "writer" for role, _, _, _ in case.peer.calls)


def test_canonical_gate_refuses_the_human_reader_type(pem):
    from agentic_task.review_gate_reader import AppIdentity
    from agentic_task.review_workflow_reads import HumanApprovalGateReader

    target = read_fixtures.target().gate_target
    reader = HumanApprovalGateReader(
        target, approval_ref=HUMAN_REF, runtime="codex", installation_id=13,
        reviewer=AppIdentity(11, "reviewer-node", canonical.RUNTIME_APP_SLUGS["codex"], pem),
        read_app=AppIdentity(12, "read-node", "reader-app", pem), sender=lambda *a: pytest.fail("no I/O"))
    allowed, failures, snapshot = canonical.merge_gate_reading(None, None, reader=reader)
    assert allowed is False and snapshot is None
    assert failures == ["reader must be the fixed authenticated VerifiedGateReader"]
    with pytest.raises(canonical.ProtocolError, match="exact PR"):
        HumanApprovalGateReader(
            target, approval_ref=HUMAN_REF.replace("pull/7", "pull/8"), runtime="codex", installation_id=13,
            reviewer=AppIdentity(11, "reviewer-node", canonical.RUNTIME_APP_SLUGS["codex"], pem),
            read_app=AppIdentity(12, "read-node", "reader-app", pem))


def _human_request_bytes(case, payload_json):
    record = deepcopy(case.record)
    record["payload"] = "__PAYLOAD__"
    return json.dumps(record, sort_keys=True).replace('"__PAYLOAD__"', payload_json).encode()


@pytest.mark.parametrize("payload_json, code", (
    ('{"human_approval_ref": "%s", "human_approval_ref": "%s"}' % (HUMAN_REF, HUMAN_REF), "invalid-json"),
    ('{"human_approval_ref": "%s", "mode": "human"}' % HUMAN_REF, "invalid-schema"),
    ('{"approval": "%s"}' % HUMAN_REF, "invalid-schema"),
    ('{"human_approval_ref": null}', "invalid-human-approval"),
    ('{"human_approval_ref": ["%s"]}' % HUMAN_REF, "invalid-human-approval"),
    ('{"human_approval_ref": "%s"}' % HUMAN_REF.replace("pull/7", "pull/8"), "invalid-human-approval"),
    ('{"human_approval_ref": "%s"}' % HUMAN_REF.replace("fixture/", "other/"), "invalid-human-approval"),
    ('{"human_approval_ref": "%s"}' % HUMAN_REF.replace("https:", "http:"), "invalid-human-approval"),
    ('{"human_approval_ref": "%s"}' % HUMAN_REF.replace("-10", "-0"), "invalid-human-approval"),
    ('{"human_approval_ref": "%s"}' % HUMAN_REF.replace("#issuecomment-10", "#discussion_r10"), "invalid-human-approval"),
    ('{"human_approval_ref": "%s\\n"}' % HUMAN_REF, "invalid-human-approval"),
    ('{"human_approval_ref": "%s "}' % HUMAN_REF, "invalid-human-approval"),
))
def test_human_approval_fields_refuse_before_credentials_or_http(tmp_path, monkeypatch, pem, payload_json, code):
    case = human_case(tmp_path, monkeypatch, pem)
    data = _human_request_bytes(case, payload_json)
    case.request_path.write_bytes(data)
    case.values["--request-sha256"] = hashlib.sha256(data).hexdigest()
    original = workflow.read_snapshot
    secret_reads = []

    def read(path, **kwargs):
        if kwargs.get("secret"):
            secret_reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(workflow, "read_snapshot", read)
    result = run_case(case)
    assert result == {"success": False, "effect": "refused", "error_code": code}
    assert not secret_reads and not case.peer.calls
    assert not (Path(case.values["--receipt"]) / "receipt.json").exists()


@pytest.mark.parametrize("operation", ("prepare", "publish", "observe"))
def test_only_integrate_accepts_a_human_approval_field(operation):
    record = request_record(operation)
    record["payload"]["human_approval_ref"] = HUMAN_REF
    with pytest.raises(workflow.WorkflowError, match="invalid-schema"):
        workflow.parse_request(json.dumps(record).encode(), operation)


def test_human_and_ordinary_integrate_requests_parse_to_distinct_modes():
    ordinary = workflow.parse_request(json.dumps(request_record("integrate")).encode(), "integrate")
    assert ordinary.human_approval_ref is None
    record = request_record("integrate")
    reference = "https://github.com/Example/project/pull/42#issuecomment-6365971358"
    record["payload"] = {"human_approval_ref": reference}
    assert workflow.parse_request(json.dumps(record).encode(), "integrate").human_approval_ref == reference


def test_observe_reconciles_a_human_integration_without_repeating_it(tmp_path, monkeypatch, pem):
    case = human_case(tmp_path, monkeypatch, pem)
    integrated = run_case(case)
    assert integrated["success"] is True, integrated
    prior = Path(case.values["--receipt"]) / "receipt.json"
    value = workflow._json(prior.read_bytes())
    inputs = SimpleNamespace(request=workflow.parse_request(json.dumps({
        **case.record, "operation": "observe",
        "payload": {"prior_receipt_file": str(prior), "prior_receipt_sha256": "e" * 64}}).encode(), "observe"),
        payload_bytes=lambda _name: prior.read_bytes())
    assert workflow._prior(inputs) == value
    for name, changed in (("approval_mode", "review"), ("human_approval_ref", HUMAN_REF + "1"),
                          ("executing_runtime", "claude"), ("reviewer_runtime", "codex"),
                          ("cross_runtime_review_replaced", False), ("human_approval_created_at", "yesterday")):
        tampered = {**value, name: changed}
        inputs.payload_bytes = lambda _name, data=json.dumps(tampered).encode(): data
        with pytest.raises(workflow.WorkflowError, match="invalid-prior-human-approval"):
            workflow._prior(inputs)
    partial = {key: item for key, item in value.items() if key != "cross_runtime_review_replaced"}
    inputs.payload_bytes = lambda _name, data=json.dumps(partial).encode(): data
    with pytest.raises(workflow.WorkflowError, match="invalid-prior-human-approval"):
        workflow._prior(inputs)
