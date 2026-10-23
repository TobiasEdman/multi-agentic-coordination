"""Digest-bound verified review operations with durable, exclusive receipts.

Only the installed verified operator entrypoint is an operational interface.
Source fixtures do not establish grants, independent review or native acceptance.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field as dataclass_field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping, Sequence
import uuid

from agentic_task import comms_protocol as canonical
from agentic_task import verified_toolchain as toolchain
from agentic_task.review_gate_reader import AppIdentity
from agentic_task.verified_context import require_verified_repo

_ROOT_NAMES = (
    "AGENTIC_VERIFIED_REPO", "AGENTIC_VERIFIED_OPERATOR_PREFIX",
    "AGENTIC_VERIFIED_RUNTIME_ROOT", "AGENTIC_VERIFIED_RELEASE_ROOT",
    "AGENTIC_VERIFIED_GIT_DIR", "AGENTIC_VERIFIED_GIT_COMMON_DIR",
)
_ROLES = toolchain._REVIEW_WORKFLOW_ROLES

_PAYLOAD_FIELDS = {
    "prepare": {"decision", "author_runtime", "body_file", "intent_file"},
    "publish": {"body_file", "body_sha256", "intent_file", "intent_sha256"},
    "integrate": set(),
    "observe": {"prior_receipt_file", "prior_receipt_sha256"},
}
# An integrate payload naming a principal's approval selects human-approval
# mode. It is part of the digest-bound request, never a launcher option.
_HUMAN_INTEGRATE_FIELDS = {"human_approval_ref"}
_HUMAN_RECEIPT_FIELDS = {"approval_mode", "human_approval_ref", "human_approval_created_at",
                         "executing_runtime", "reviewer_runtime", "cross_runtime_review_replaced"}


class WorkflowError(ValueError):
    """A stable, non-secret refusal code; never wrap arbitrary exception text."""


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise WorkflowError(code)


def _path(value: Any) -> Path:
    _require(isinstance(value, str) and bool(value), "invalid-path")
    try:
        result = toolchain._absolute_normalized(Path(value), "workflow path")
        _require(str(result) == value, "invalid-path")
        return result
    except (ValueError, OSError, toolchain.VerificationError):
        raise WorkflowError("invalid-path") from None


def _digest(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def parse_arguments(arguments: Sequence[str]) -> dict[str, str]:
    """Use the exact pre-import launcher grammar; keep child diagnostics stable."""
    try:
        return toolchain._review_workflow_arguments(list(arguments))
    except toolchain.VerificationError as error:
        raise WorkflowError(str(error)) from None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        _require(name not in result, "duplicate-json-field")
        result[name] = value
    return result


def _invalid_constant(_value: str) -> None:
    raise WorkflowError("nonfinite-json-value")


def _json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8", "strict"), object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise WorkflowError("invalid-json") from None


def _fields(value: Any, expected: set[str]) -> dict[str, Any]:
    _require(isinstance(value, dict) and set(value) == expected, "invalid-schema")
    return value


def _identity(value: Any, *, role: str) -> dict[str, Any]:
    expected = {"app_id", "node_id", "slug"}
    if role in {"reader", "coordinator"}:
        expected.add("installation_id")
    if role == "coordinator":
        expected |= {"bot_id", "bot_node_id"}
    value = _fields(value, expected)
    for field in expected:
        item = value[field]
        if field in {"app_id", "installation_id", "bot_id"}:
            _require(type(item) is int and item > 0, "invalid-identity")
        else:
            _require(isinstance(item, str) and bool(item)
                     and not any(ord(character) < 32 or ord(character) == 127 for character in item),
                     "invalid-identity")
    return value.copy()


@dataclass(frozen=True)
class Request:
    operation: str
    remote: str
    runtime: str
    target: Any
    reviewer: Mapping[str, Any]
    reader: Mapping[str, Any]
    coordinator: Any
    payload: Mapping[str, Any]

    @property
    def human_approval_ref(self) -> str | None:
        return self.payload.get("human_approval_ref") if self.operation == "integrate" else None

    def expectations(self) -> dict[str, Any]:
        target = asdict(self.target)
        target["pr_number"] = target.pop("number")
        target["pr_id"] = target.pop("pull_id")
        target["pr_node_id"] = target.pop("pull_node_id")
        return {"runtime": self.runtime, "target": target, "reviewer": dict(self.reviewer),
                "reader": dict(self.reader), "coordinator": asdict(self.coordinator)}


def parse_request(data: bytes, operation: str) -> Request:
    from agentic_task.review_workflow_reads import CoordinatorIdentity, WorkflowTarget, human_approval_ref

    _require(len(data) <= 32 * 1024, "request-too-large")
    record = _fields(_json(data), {"schema_version", "operation", "remote", "runtime", "target",
                                  "reviewer", "reader", "coordinator", "payload"})
    _require(record["schema_version"] == "1" and operation in _ROLES
             and record["operation"] == operation, "invalid-operation")
    remote = record["remote"]
    _require(isinstance(remote, str)
             and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", remote) is not None,
             "invalid-remote")
    runtime = record["runtime"]
    _require(isinstance(runtime, str) and runtime in {"claude", "codex"}, "invalid-runtime")
    values = _fields(record["target"], {
        "owner", "repository", "repository_id", "repository_node_id", "pr_number", "pr_id",
        "pr_node_id", "head_ref", "head_sha", "base_ref", "base_sha",
    }).copy()
    for field in ("head_sha", "base_sha"):
        _require(isinstance(values[field], str)
                 and re.fullmatch(r"[0-9a-f]{40}", values[field]) is not None, "invalid-target")
    values["number"] = values.pop("pr_number")
    values["pull_id"] = values.pop("pr_id")
    values["pull_node_id"] = values.pop("pr_node_id")
    try:
        target = WorkflowTarget(**values)
    except (ValueError, TypeError, canonical.ProtocolError):
        raise WorkflowError("invalid-target") from None
    reviewer = _identity(record["reviewer"], role="reviewer")
    reader = _identity(record["reader"], role="reader")
    try:
        coordinator = CoordinatorIdentity(**_identity(record["coordinator"], role="coordinator"))
    except (ValueError, TypeError):
        raise WorkflowError("invalid-identity") from None
    _require(reviewer["slug"] == canonical.RUNTIME_APP_SLUGS[runtime], "reviewer-runtime-mismatch")
    _require(coordinator.slug == "multi-agentic-coordinator", "untrusted-coordinator")
    expected = _PAYLOAD_FIELDS[operation]
    if operation == "integrate" and isinstance(record["payload"], dict) and record["payload"]:
        expected = _HUMAN_INTEGRATE_FIELDS
    payload = _fields(record["payload"], expected).copy()
    if "human_approval_ref" in payload:
        # The executing runtime is the approval's author; the gate binds the
        # comment's author runtime to it, and its reviewer App to the slug.
        _require(human_approval_ref(target, payload["human_approval_ref"]), "invalid-human-approval")
    for name, value in payload.items():
        if name.endswith("_file"):
            _path(value)
        elif name.endswith("_sha256"):
            _require(_digest(value), "invalid-payload-digest")
    if operation == "prepare":
        _require(isinstance(payload["decision"], str) and payload["decision"] in {"PASS", "BLOCK"}, "invalid-decision")
        _require(isinstance(payload["author_runtime"], str)
                 and payload["author_runtime"] in {"claude", "codex", "mistral"}
                 and payload["author_runtime"] != runtime, "invalid-author")
    return Request(operation, remote, runtime, target, reviewer, reader, coordinator, payload)


@dataclass(frozen=True)
class Snapshot:
    data: bytes = dataclass_field(repr=False)
    file_marker: str
    directory_marker: str
    directory_identity: tuple[int, int, int, int, int]


def read_snapshot(path: Path, *, limit: int, secret: bool = False) -> Snapshot:
    directory = toolchain._open_directory_chain(path.parent, "workflow input parent")
    try:
        parent = os.fstat(directory)
        before = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        _require(before.st_uid == os.getuid(), "input-owner")
        if secret:
            _require(parent.st_uid == os.getuid() and stat.S_IMODE(parent.st_mode) == 0o700
                     and stat.S_IMODE(before.st_mode) == 0o600, "credential-mode")
        data = toolchain._read_regular_at(directory, path.name, path, max_bytes=limit)
        marker = toolchain._config_marker(before)
        parent_marker = toolchain._config_marker(parent)
        _require(marker == toolchain._config_marker(os.stat(path.name, dir_fd=directory,
                                                            follow_symlinks=False))
                 and parent_marker == toolchain._config_marker(os.fstat(directory)),
                 "input-changed")
        _require(bool(data), "empty-input")
        return Snapshot(data, marker, parent_marker,
                        (parent.st_dev, parent.st_ino, parent.st_uid, parent.st_gid, parent.st_mode))
    finally:
        os.close(directory)


def verified_context(values: Mapping[str, str]) -> tuple[Path, tuple[Path, ...]]:
    _require(os.environ.get("AGENTIC_VERIFIED_MODE") == "1"
             and values["--repo"] == os.environ.get("AGENTIC_VERIFIED_REPO"),
             "verified-operator-required")
    repo = require_verified_repo(values["--repo"])
    try:
        roots = json.loads(os.environ["AGENTIC_VERIFIED_WORKFLOW_ROOTS"])
    except (KeyError, ValueError):
        raise WorkflowError("verified-roots-required") from None
    _require(isinstance(roots, list) and len(roots) == 6
             and all(isinstance(root, str) and root for root in roots)
             and roots == [os.environ.get(name) for name in _ROOT_NAMES], "verified-roots-required")
    return repo, tuple(_path(root) for root in roots)


def require_local(repo: Path, request: Request) -> None:
    for suffix in ("url", "pushurl"):
        result = toolchain._run_bounded(
            [os.environ["AGENTIC_GIT_EXECUTABLE"], "-C", str(repo), "config", "--local",
             "--no-includes", "--get-all", f"remote.{request.remote}.{suffix}"],
            environment=dict(os.environ), max_bytes=4096, timeout=10,
        )
        if suffix == "pushurl" and result.returncode == 1 and not result.stdout:
            continue
        _require(result.returncode == 0 and bool(result.stdout), "remote-unavailable")
        for url in result.stdout.decode("utf-8", "strict").splitlines():
            match = toolchain._CLAIM_AUTHORITY_REMOTE_URL_PATTERN.fullmatch(url)
            _require(match is not None and (match.group("owner"), match.group("repo"))
                     == (request.target.owner, request.target.repository), "remote-mismatch")


def app_identity(expected: Mapping[str, Any], key: bytes) -> AppIdentity:
    return AppIdentity(expected["app_id"], expected["node_id"], expected["slug"], key)


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


class OperationReceipt:
    """Exclusive directory, stable descriptor and atomic fsynced JSON state."""

    def __init__(self, path: Path, request: Request, request_sha256: str):
        self.path = path
        self._parent = toolchain._open_directory_chain(path.parent, "workflow receipt parent")
        self._directory = -1
        self._snapshot: Snapshot | None = None
        self.persistence_failed = False
        try:
            os.mkdir(path.name, mode=0o700, dir_fd=self._parent)
            self._directory = toolchain._open_directory_chain(path, "workflow receipt")
            marker = os.fstat(self._directory)
            _require(marker.st_uid == os.getuid() and stat.S_IMODE(marker.st_mode) == 0o700,
                     "receipt-mode")
            self._identity = (marker.st_dev, marker.st_ino)
            # Persist the new reservation entry, not just its future contents.
            os.fsync(self._parent)
            self.record = {
                "schema_version": "1", "operation": request.operation,
                "operation_id": str(uuid.uuid4()), "request_sha256": request_sha256,
                **request.expectations(), "created_at": timestamp(), "updated_at": timestamp(),
                "phase": "reserved", "effect": "refused", "reader_cleanup": "not-attempted",
                "writer_cleanup": "not-attempted", "error_code": None,
            }
            self.persist()
        except Exception:
            self.close()
            raise

    def _check(self) -> None:
        descriptor = toolchain._open_directory_chain(self.path, "workflow receipt")
        try:
            marker = os.fstat(descriptor)
            _require((marker.st_dev, marker.st_ino) == self._identity
                     and marker.st_uid == os.getuid() and stat.S_IMODE(marker.st_mode) == 0o700,
                     "receipt-changed")
        finally:
            os.close(descriptor)
        if self._snapshot is not None:
            current = read_snapshot(self.path / "receipt.json", limit=64 * 1024)
            # The directory's mtime legitimately changes during our atomic write.
            _require(current.data == self._snapshot.data
                     and current.file_marker == self._snapshot.file_marker, "receipt-changed")

    def persist(self, **changes: Any) -> None:
        # A lost receipt transition is sticky even if a later cleanup write
        # succeeds. Only a separate read-only observation can reconcile it.
        if self.persistence_failed and (
            self.record.get("effect") in {"attempted", "confirmed", "uncertain"}
            or changes.get("effect") in {"attempted", "confirmed", "uncertain"}
        ):
            changes["effect"] = "uncertain"
        try:
            self._persist(**changes)
        except Exception:
            self.persistence_failed = True
            raise

    def _persist(self, **changes: Any) -> None:
        self._check()
        self.record.update(changes, updated_at=timestamp())
        data = (json.dumps(self.record, sort_keys=True, separators=(",", ":")) + "\n").encode()
        _require(len(data) <= 64 * 1024, "receipt-too-large")
        temporary = ".receipt-" + uuid.uuid4().hex
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=self._directory)
        try:
            marker = os.fstat(descriptor)
            _require(marker.st_uid == os.getuid() and stat.S_IMODE(marker.st_mode) == 0o600,
                     "receipt-mode")
            offset = 0
            while offset < len(data):
                written = os.write(descriptor, data[offset:])
                _require(written > 0, "receipt-short-write")
                offset += written
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        self._check()
        os.replace(temporary, "receipt.json", src_dir_fd=self._directory,
                   dst_dir_fd=self._directory)
        os.fsync(self._directory)
        self._snapshot = read_snapshot(self.path / "receipt.json", limit=64 * 1024)
        _require(self._snapshot.data == data, "receipt-changed")

    def close(self) -> None:
        if self._directory >= 0:
            os.close(self._directory)
            self._directory = -1
        if self._parent >= 0:
            os.close(self._parent)
            self._parent = -1


def _overlap(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def _encoded(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


@dataclass
class BoundInputs:
    values: Mapping[str, str]
    repo: Path
    roots: tuple[Path, ...]
    request: Request
    snapshots: dict[Path, tuple[Snapshot, int, bool]] = dataclass_field(repr=False)
    keys: dict[str, bytes] = dataclass_field(default_factory=dict, repr=False)

    def read(self, path: Path, limit: int, *, secret: bool = False) -> bytes:
        snapshot = read_snapshot(path, limit=limit, secret=secret)
        self.snapshots[path] = (snapshot, limit, secret)
        return snapshot.data

    def credentials(self) -> None:
        for role in _ROLES[self.request.operation]:
            self.keys[role] = self.read(_path(self.values[f"--{role}-key-file"]),
                                        64 * 1024, secret=True)

    def recheck(self) -> None:
        repo, roots = verified_context(self.values)
        _require(repo == self.repo and roots == self.roots, "verified-context-changed")
        require_local(repo, self.request)
        for path, (previous, limit, secret) in self.snapshots.items():
            current = read_snapshot(path, limit=limit, secret=secret)
            # Our exclusive outputs can legitimately change parent timestamps.
            # Each read still proves full metadata stability and checks ACLs.
            _require(current.data == previous.data and current.file_marker == previous.file_marker
                     and current.directory_identity == previous.directory_identity, "input-changed")

    def payload_bytes(self, name: str) -> bytes:
        return self.snapshots[_path(self.request.payload[name])][0].data


def bind_inputs(values: Mapping[str, str]) -> BoundInputs:
    repo, roots = verified_context(values)
    request_path = _path(values["--request-file"])
    receipt = _path(values["--receipt"])
    key_paths = [_path(values[f"--{role}-key-file"]) for role in _ROLES[values["operation"]]]
    _require(request_path not in key_paths, "overlapping-inputs")
    _require(not any(_overlap(request_path.parent, key.parent) for key in key_paths),
             "credential-root-overlap")
    initial = read_snapshot(request_path, limit=32 * 1024)
    _require(_sha256(initial.data) == values["--request-sha256"], "request-digest-mismatch")
    request = parse_request(initial.data, values["operation"])
    require_local(repo, request)
    inputs = BoundInputs(dict(values), repo, roots, request,
                         {request_path: (initial, 32 * 1024, False)})
    artifact_paths = [request_path] + [_path(value) for name, value in request.payload.items()
                                      if name.endswith("_file")]
    all_files = key_paths + artifact_paths
    _require(len(all_files) == len(set(all_files)), "overlapping-inputs")
    _require(not any(_overlap(path, receipt) for path in all_files), "overlapping-receipt")
    _require(not any(_overlap(receipt, root) for root in roots), "receipt-overlaps-trust-root")
    for key in key_paths:
        _require(not any(_overlap(key.parent, root) for root in roots)
                 and not _overlap(key.parent, receipt)
                 and not any(_overlap(key.parent, path.parent) for path in artifact_paths),
                 "credential-root-overlap")
    if request.operation == "prepare":
        for path in artifact_paths[1:]:
            _require(not any(_overlap(path.parent, root) for root in roots), "output-root-overlap")
            parent = toolchain._open_directory_chain(path.parent, "workflow output parent")
            try:
                try:
                    os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise WorkflowError("output-exists")
            finally:
                os.close(parent)
    else:
        for name, value in request.payload.items():
            if name.endswith("_file"):
                limit = 48000 if name == "body_file" else 64 * 1024
                data = inputs.read(_path(value), limit)
                _require(_sha256(data) == request.payload[name[:-5] + "_sha256"],
                         "payload-digest-mismatch")
    return inputs


def _verdict(request: Request, decision: str, author: str) -> dict[str, str]:
    t = request.target
    result = {"decision": decision, "work_object": f"{t.repo}#{t.number}",
              "head_sha": t.head_sha, "base_ref_name": t.base_ref, "base_sha": t.base_sha,
              "reviewer_runtime": request.runtime, "author_runtime": author}
    canonical.validate_verdict({**result, "durable_ref": "unpublished", "durable_ts": timestamp()})
    return result


def _human_verdict(request: Request) -> dict[str, str]:
    """The only tuple a human approval can carry: the request's, authored by its runtime."""
    t = request.target
    result = {"decision": "PASS", "work_object": f"{t.repo}#{t.number}",
              "head_sha": t.head_sha, "base_ref_name": t.base_ref, "base_sha": t.base_sha,
              "reviewer_runtime": "human", "author_runtime": request.runtime}
    canonical.validate_verdict({**result, "durable_ref": "unpublished", "durable_ts": timestamp()})
    return result


def _human_commit_message(verdict: Mapping[str, Any], base_sha: str, runtime: str) -> str:
    """The legacy CLI's human-approval message, byte for byte."""
    return (
        f"Human approval replaced cross-runtime review: {verdict['durable_ref']}\n\n"
        f"Executed by {runtime}; no cross-runtime review claimed.\n\n"
        f"Verified-by: authenticated human-approval gate on "
        f"{verdict['head_sha']} against {base_sha}\n"
    )


def _writer_target(request: Request, *, gate_base: str | None = None):
    from agentic_task.github_app import OperatorCommentTarget

    t, c = request.target, request.coordinator
    return OperatorCommentTarget(
        owner=t.owner, repository=t.repository, repository_id=t.repository_id,
        repository_node_id=t.repository_node_id, pr_number=t.number, pr_node_id=t.pull_node_id,
        head_ref=t.head_ref, head_sha=t.head_sha, base_ref=t.base_ref,
        base_sha=t.base_sha if gate_base is None else gate_base,
        app_id=c.app_id, app_node_id=c.node_id, app_slug=c.slug,
        installation_id=c.installation_id, bot_id=c.bot_id, bot_node_id=c.bot_node_id,
    )


def _intent(request: Request, body: bytes) -> dict[str, Any]:
    return {"schema_version": "1", "remote": request.remote,
            **asdict(_writer_target(request)), "body_sha256": _sha256(body)}


def _publication(inputs: BoundInputs) -> tuple[dict[str, Any], str]:
    body = inputs.payload_bytes("body_file").decode("utf-8", "strict")
    lines = canonical._verdict_lines(body)
    _require(len(lines) == 1, "invalid-verdict-body")
    selected = canonical._verdict_fields(lines[0])
    expected = _verdict(inputs.request, selected["decision"], selected["author_runtime"])
    _require(selected == expected, "verdict-tuple-mismatch")
    canonical._refuse_hidden_block(body, lines, canonical._expected_verdict_key(expected))
    _require(_encoded(_json(inputs.payload_bytes("intent_file")))
             == _encoded(_intent(inputs.request, body.encode())),
             "publication-intent-mismatch")
    return selected, body


def _prior(inputs: BoundInputs) -> dict[str, Any]:
    value = _json(inputs.payload_bytes("prior_receipt_file"))
    common = {"schema_version", "operation", "operation_id", "request_sha256", "runtime", "target",
              "reviewer", "reader", "coordinator", "created_at", "updated_at", "phase", "effect",
              "reader_cleanup", "writer_cleanup", "error_code"}
    optional = {"body_sha256", "intent_sha256", "comment_id", "comment_url", "tuple_current",
                "selected_carrier", "selected_verdict_sha256", "selected_digest_kind",
                "reviewed_base", "gate_base", "merge_sha", "parents"} | _HUMAN_RECEIPT_FIELDS
    _require(isinstance(value, dict) and common <= value.keys()
             and value.keys() <= common | optional, "invalid-prior-receipt")
    _require(value["schema_version"] == "1" and value["operation"] in ("publish", "integrate")
             and value["effect"] in ("attempted", "confirmed", "uncertain")
             and _digest(value["request_sha256"]), "invalid-prior-receipt")
    try:
        _require(str(uuid.UUID(value["operation_id"])) == value["operation_id"], "invalid-prior-id")
        canonical.parse_ts(value["created_at"])
        canonical.parse_ts(value["updated_at"])
    except (ValueError, TypeError, AttributeError):
        raise WorkflowError("invalid-prior-receipt") from None
    _require(all(_encoded(value[name]) == _encoded(expected)
                 for name, expected in inputs.request.expectations().items()),
             "prior-tuple-mismatch")
    if value["operation"] == "publish":
        _require(_digest(value.get("body_sha256")) and _digest(value.get("intent_sha256")),
                 "invalid-prior-publication")
        identifier = value.get("comment_id")
        _require(identifier is None or type(identifier) is int and 0 < identifier < 10**20,
                 "invalid-prior-comment")
        _require(not _HUMAN_RECEIPT_FIELDS & value.keys(), "invalid-prior-publication")
    else:
        for field_name in ("reviewed_base", "gate_base"):
            item = value.get(field_name)
            _require(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{40}", item) is not None,
                     "invalid-prior-integration")
        _require(value["reviewed_base"] == inputs.request.target.base_sha,
                 "prior-reviewed-base-mismatch")
        merge_sha = value.get("merge_sha")
        _require(merge_sha is None or isinstance(merge_sha, str)
                 and re.fullmatch(r"[0-9a-f]{40}", merge_sha) is not None, "invalid-prior-merge")
        _require(_digest(value.get("selected_verdict_sha256"))
                 and value.get("selected_digest_kind") == "normalized-selected-verdict-v1",
                 "invalid-prior-carrier")
        t = inputs.request.target
        _require(isinstance(value.get("selected_carrier"), str)
                 and re.fullmatch(rf"https://github\.com/{re.escape(t.repo)}/pull/{t.number}#issuecomment-[1-9][0-9]*",
                                  value["selected_carrier"]) is not None, "invalid-prior-carrier")
        human = _HUMAN_RECEIPT_FIELDS & value.keys()
        if human:
            _require(human == _HUMAN_RECEIPT_FIELDS and value["approval_mode"] == "human"
                     and value["human_approval_ref"] == value["selected_carrier"]
                     and value["reviewer_runtime"] == "human"
                     and value["executing_runtime"] == inputs.request.runtime
                     and value["cross_runtime_review_replaced"] is True,
                     "invalid-prior-human-approval")
            try:
                canonical.parse_ts(value["human_approval_created_at"])
            except (ValueError, TypeError, AttributeError):
                raise WorkflowError("invalid-prior-human-approval") from None
    return value


def _exclusive_output(path: Path, data: bytes) -> Snapshot:
    parent = toolchain._open_directory_chain(path.parent, "workflow output parent")
    try:
        descriptor = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=parent)
        try:
            offset = 0
            while offset < len(data):
                written = os.write(descriptor, data[offset:])
                _require(written > 0, "output-short-write")
                offset += written
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.fsync(parent)
    finally:
        os.close(parent)
    snapshot = read_snapshot(path, limit=max(len(data), 1))
    _require(snapshot.data == data, "output-changed")
    return snapshot


def _preflight(inputs: BoundInputs, receipt: OperationReceipt, *, author: str,
               sender, clock, monotonic) -> dict:
    from agentic_task.review_workflow_reads import WorkflowReadSession

    request = inputs.request
    reader = WorkflowReadSession(
        request.target, purpose="preflight", runtime=request.runtime,
        read_app=app_identity(request.reader, inputs.keys["reader"]),
        installation_id=request.reader["installation_id"],
        reviewer=app_identity(request.reviewer, inputs.keys["reviewer"]),
        sender=sender, clock=clock, monotonic=monotonic,
    )
    receipt.persist(phase="preflight")
    try:
        with reader.session():
            result = reader.preflight(author_runtime=author)
    finally:
        receipt.persist(reader_cleanup=reader.cleanup_status)
    _require(reader.cleanup_status == "completed", "reader-cleanup-unconfirmed")
    return result


def _prepare(inputs: BoundInputs, receipt: OperationReceipt, *, sender, clock, monotonic) -> None:
    from agentic_task.verdict_publication import verdict_body

    request = inputs.request
    evidence = _preflight(inputs, receipt, author=request.payload["author_runtime"],
                          sender=sender, clock=clock, monotonic=monotonic)
    body = verdict_body(_verdict(request, request.payload["decision"], evidence["author_runtime"])).encode()
    intent = _encoded(_intent(request, body))
    inputs.recheck()
    receipt.persist(phase="preparation-intent", body_sha256=_sha256(body),
                    intent_sha256=_sha256(intent), effect="attempted")
    for name, data in (("body_file", body), ("intent_file", intent)):
        path = _path(request.payload[name])
        snapshot = _exclusive_output(path, data)
        inputs.snapshots[path] = (snapshot, max(len(data), 1), False)
    inputs.recheck()
    receipt.persist(phase="prepared", effect="confirmed")


class _PublishedCarrier:
    """Single immutable readback adapter for the existing canonical parser."""

    def __init__(self, value: dict):
        self._value = _json(_encoded(value))

    def carrier(self, identifier: int) -> dict:
        _require(type(identifier) is int and self._value.get("id") == identifier,
                 "published-carrier-mismatch")
        return _json(_encoded(self._value))


def _writer_cleanup(writer, receipt: OperationReceipt, *, confirmed: bool) -> None:
    attempted = (getattr(writer, "post_attempted", False)
                 or getattr(writer, "integration_attempted", False))
    try:
        writer.close_publisher()
    except Exception:
        pass  # The transport retains its stable, independent cleanup state.
    cleanup = writer.cleanup_state
    if cleanup == "not_needed":
        cleanup = "not-attempted"
    changes = {"writer_cleanup": cleanup,
               "effect": "confirmed" if confirmed else "uncertain" if attempted else "refused"}
    if hasattr(writer, "observed_comment_id"):
        changes["comment_id"] = writer.observed_comment_id
    receipt.persist(**changes)
    _require(cleanup in {"completed", "not-attempted"}, "writer-cleanup-unconfirmed")


def _publish(inputs: BoundInputs, receipt: OperationReceipt, *, publication, sender,
             clock, monotonic) -> None:
    from agentic_task.github_app import BoundedGitHubSender, OperatorCommentTransport

    selected, body = publication
    _preflight(inputs, receipt, author=selected["author_runtime"],
               sender=sender, clock=clock, monotonic=monotonic)
    inputs.recheck()
    receipt.persist(phase="publication-authorized", body_sha256=inputs.request.payload["body_sha256"],
                    intent_sha256=inputs.request.payload["intent_sha256"])
    writer = OperatorCommentTransport(_writer_target(inputs.request), body,
                                      private_key_pem=inputs.keys["coordinator"],
                                      sender=(sender if sender is not None else
                                              BoundedGitHubSender(inherit_network_environment=False)),
                                      clock=clock)
    confirmed = False
    try:
        receipt.persist(phase="writer-started")
        writer.open_publisher()
        inputs.recheck()
        receipt.persist(phase="publication-intent", effect="attempted")
        result = writer.publish()
        # Added to the existing writer when shared-source integration is ready;
        # a missing authenticated readback refuses rather than synthesizes it.
        artifact = writer.observed_artifact
        _require(isinstance(artifact, dict), "published-carrier-unavailable")
        durable = {**selected, "durable_ref": result["url"], "durable_ts": artifact.get("created_at")}
        canonical.verify_durable_verdict(durable, reader=_PublishedCarrier(artifact))
        confirmed = True
        receipt.persist(phase="publication-confirmed", effect="confirmed", comment_id=result["id"],
                        comment_url=result["url"], tuple_current=result["tuple_current"])
    finally:
        _writer_cleanup(writer, receipt, confirmed=confirmed)


def _integrate(inputs: BoundInputs, receipt: OperationReceipt, *, sender, clock, monotonic,
               gate_now: datetime | None = None) -> None:
    from agentic_task.github_app import BoundedGitHubSender, PullIntegrationTransport
    from agentic_task.pull_integration import _commit_message
    from agentic_task.review_gate_reader import VerifiedGateReader
    from agentic_task.review_workflow_reads import HumanApprovalGateReader, human_approval_gate_reading

    request = inputs.request
    human = request.human_approval_ref
    identities = dict(
        reviewer=app_identity(request.reviewer, inputs.keys["reviewer"]), runtime=request.runtime,
        read_app=app_identity(request.reader, inputs.keys["reader"]),
        installation_id=request.reader["installation_id"], sender=sender, clock=clock, monotonic=monotonic,
    )
    if human is None:
        reader = VerifiedGateReader(request.target.gate_target, **identities)
        receipt.persist(phase="gate-reading")
    else:
        reader = HumanApprovalGateReader(request.target.gate_target, approval_ref=human, **identities)
        receipt.persist(phase="gate-reading", approval_mode="human", human_approval_ref=human)
    try:
        if human is None:
            allowed, failures, snapshot = canonical.merge_gate_reading(None, None, now=gate_now, reader=reader)
        else:
            allowed, failures, snapshot = human_approval_gate_reading(reader, now=gate_now)
    finally:
        receipt.persist(reader_cleanup=reader.cleanup_status)
    # A refusing gate may leave no selected evidence; refuse on its result first.
    _require(allowed is True and not failures and isinstance(snapshot, dict)
             and reader.cleanup_status == "completed", "gate-refused")
    selected = reader.selected_verdict
    _require(isinstance(selected, dict), "gate-refused")
    expected = (_verdict(request, "PASS", selected["author_runtime"]) if human is None
                else _human_verdict(request))
    _require(all(selected.get(name) == value for name, value in expected.items()), "gate-tuple-mismatch")
    _require(human is None or selected.get("durable_ref") == human, "gate-tuple-mismatch")
    _require(snapshot.get("head_sha") == request.target.head_sha
             and snapshot.get("base_ref_name") == request.target.base_ref, "gate-snapshot-mismatch")
    gate_base = snapshot.get("base_sha")
    _require(isinstance(gate_base, str) and re.fullmatch(r"[0-9a-f]{40}", gate_base) is not None,
             "gate-base-invalid")
    # The evaluator already refuses a human carry-forward; restated where the
    # writer's first parent is bound, so neither check can silently lapse.
    _require(human is None or gate_base == selected["base_sha"], "human-approval-base-changed")
    inputs.recheck()
    authorized = dict(selected_carrier=selected["durable_ref"],
                      selected_verdict_sha256=_sha256(_encoded(selected)),
                      selected_digest_kind="normalized-selected-verdict-v1",
                      reviewed_base=selected["base_sha"], gate_base=gate_base)
    if human is not None:
        authorized.update(executing_runtime=request.runtime, reviewer_runtime="human",
                          human_approval_created_at=selected["durable_ts"],
                          cross_runtime_review_replaced=True)
    receipt.persist(phase="integration-authorized", **authorized)
    message = (_commit_message(selected, gate_base) if human is None
               else _human_commit_message(selected, gate_base, request.runtime))
    writer = PullIntegrationTransport(_writer_target(request, gate_base=gate_base),
                                       private_key_pem=inputs.keys["coordinator"],
                                       sender=(sender if sender is not None else
                                              BoundedGitHubSender(inherit_network_environment=False)),
                                      clock=clock)
    confirmed = False
    try:
        receipt.persist(phase="writer-started")
        writer.open_publisher()
        inputs.recheck()
        receipt.persist(phase="integration-intent", effect="attempted")
        result = writer.integrate(commit_message=message)
        confirmed = True
        receipt.persist(phase="integration-confirmed", effect="confirmed",
                        merge_sha=result["sha"], parents=result["parents"])
    finally:
        _writer_cleanup(writer, receipt, confirmed=confirmed)


def _observe(inputs: BoundInputs, receipt: OperationReceipt, *, prior, sender, clock, monotonic) -> None:
    from agentic_task.review_workflow_reads import WorkflowReadSession

    request = inputs.request
    purpose = "observe-publication" if prior["operation"] == "publish" else "observe-integration"
    reader = WorkflowReadSession(
        request.target, purpose=purpose, runtime=request.runtime,
        read_app=app_identity(request.reader, inputs.keys["reader"]),
        installation_id=request.reader["installation_id"], coordinator=request.coordinator,
        sender=sender, clock=clock, monotonic=monotonic,
    )
    receipt.persist(phase="observing", prior_operation_id=prior["operation_id"],
                    causality="matching-primary-effect-does-not-identify-the-causing-invocation")
    inputs.recheck()
    try:
        with reader.session():
            if prior["operation"] == "publish":
                result = reader.observe_publication(comment_id=prior.get("comment_id"),
                                                    body_sha256=prior["body_sha256"])
            else:
                result = reader.observe_integration(gate_base=prior["gate_base"],
                                                    expected_merge_sha=prior.get("merge_sha"))
    finally:
        changes = {"reader_cleanup": reader.cleanup_status}
        observed = reader.observation_snapshot
        if observed is not None:
            changes.update(observed)
        receipt.persist(**changes)
    inputs.recheck()
    _require(reader.cleanup_status == "completed", "reader-cleanup-unconfirmed")
    receipt.persist(phase="observed", **result)


def run(values: Mapping[str, str], *, sender=None, clock=None, monotonic=None) -> dict[str, Any]:
    """Execute one operation using real canonical gate code and bounded transports.

    The sender/clock seam is instance-scoped for disposable synthetic tests.
    No gate result, evaluator, reader factory or ambient credential is accepted.
    """
    import time

    receipt = None
    try:
        # Re-run the closed grammar even for direct Python callers.
        arguments = [values["operation"]]
        for name, value in values.items():
            if name != "operation":
                arguments.extend((name, value))
        values = parse_arguments(arguments)
        inputs = bind_inputs(values)
        publication = _publication(inputs) if inputs.request.operation == "publish" else None
        prior = _prior(inputs) if inputs.request.operation == "observe" else None
        receipt = OperationReceipt(_path(values["--receipt"]), inputs.request, values["--request-sha256"])
        inputs.credentials()
        inputs.recheck()
        # Each real transport creates and closes its own no-environment sender.
        # Synthetic seams can share a callable that implements the fixed routes.
        timing = {"sender": sender, "clock": clock or time.time, "monotonic": monotonic or time.monotonic}
        operation = inputs.request.operation
        if operation == "prepare":
            _prepare(inputs, receipt, **timing)
        elif operation == "publish":
            _publish(inputs, receipt, publication=publication, **timing)
        elif operation == "integrate":
            # Frozen synthetic clocks must agree across transport and evaluator.
            # Real execution leaves now=None so canonical evaluation samples it
            # after evidence collection, never before the final read_at.
            gate_now = datetime.fromtimestamp(clock(), timezone.utc) if clock is not None else None
            _integrate(inputs, receipt, gate_now=gate_now, **timing)
        else:
            _observe(inputs, receipt, prior=prior, **timing)
        success = (receipt.record["effect"] == "confirmed"
                   and receipt.record["reader_cleanup"] == "completed"
                   and receipt.record["writer_cleanup"] in {"completed", "not-attempted"})
        return {"success": success, **receipt.record}
    except Exception as error:
        code = str(error) if isinstance(error, WorkflowError) else "operation-failed"
        if receipt is None:
            return {"success": False, "effect": "refused", "error_code": code}
        if receipt.persistence_failed:
            code = "receipt-persistence-failed"
        changes = {"error_code": code}
        if receipt.record["effect"] == "attempted":
            changes["effect"] = "uncertain"
        try:
            receipt.persist(**changes)
        except Exception:
            return {"success": False, "operation_id": receipt.record["operation_id"],
                    "effect": "uncertain", "error_code": "receipt-persistence-failed"}
        return {"success": False, **receipt.record}
    finally:
        if receipt is not None:
            receipt.close()


def main(arguments: Sequence[str] | None = None) -> int:
    import sys

    arguments = list(sys.argv[1:] if arguments is None else arguments)
    if arguments == ["--help"]:
        print("agentic-review-workflow {prepare,publish,integrate,observe} "
              "--repo ABS --request-file ABS --request-sha256 SHA256 --receipt ABS "
              "[operation-specific --ROLE-key-file ABS]")
        return 0
    try:
        result = run(parse_arguments(arguments))
    except Exception:
        result = {"success": False, "effect": "refused", "error_code": "invalid-arguments"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
