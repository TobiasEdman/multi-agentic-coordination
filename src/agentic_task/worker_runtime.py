"""Fail-closed process and daemon runtime for autonomous assignment workers.

``WorkerController`` owns the authorization protocol.  This module adds the
two runtime boundaries which must not be implemented by an in-process model
adapter:

* :class:`FreshProcessJSONAdapter` starts one clean subprocess for each
  assignment and gives it only immutable JSON review material; and
* :class:`WorkerDaemon` supervises polling, idle heartbeats, bounded retry and
  whole-binding recreation after session or credential failure.

The service-signed input bundle is never modified.  Exact Git review material
is derived into a separate, ephemeral top-level field for the child process.
No child output or exception text is copied into runtime errors or events.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass, replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Protocol, Sequence
from uuid import uuid4

from agentic_task.backend import CoordinationBackend
from agentic_task.goal_contract import ESCALATION_REASONS
from agentic_task.model_provider import (
    JSONModelProvider,
    ModelProviderError,
    ModelProviderResult,
    ModelProviderUsage,
    ProviderCostRates,
    ProviderUsageBudget,
    UsageJSONModelProvider,
)
from agentic_task.worker import (
    AdjudicationResult,
    IntegrationDecision,
    MonitorDecision,
    ReviewDecision,
    RollbackProposalDecision,
    WorkerContext,
    WorkerDecision,
    WorkerError,
    WorkerRunResult,
)
from agentic_task.reviewer_policy import (
    REVIEWER_SYSTEM_POLICY_SHA256,
    REVIEWER_SYSTEM_POLICY_VERSION,
)


_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_EVENT_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_SAFE_OPERATION = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_USAGE_BINDING_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_USAGE_PROVIDER = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
_USAGE_MODEL = re.compile(r"[^\x00-\x20\x7f]{1,200}\Z")
_USAGE_RECORD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/=-]{0,255}\Z")
_MAX_USAGE_LEDGER_BYTES = 128 * 1024 * 1024
_MAX_USAGE_LEDGER_RECORDS = 1_000_000
_USAGE_OUTCOMES = frozenset(
    {
        "api_key_unavailable",
        "assignment_budget_exceeded",
        "completed",
        "incompatible_output_schema",
        "invalid_model_context",
        "model_provider_configuration_error",
        "provider_budget_exceeded",
        "provider_failed",
        "provider_http_status",
        "provider_incomplete",
        "provider_invalid_content_type",
        "provider_invalid_output_json",
        "provider_invalid_response",
        "provider_max_tokens",
        "provider_redirect_denied",
        "provider_refusal",
        "provider_request_too_large",
        "provider_response_too_large",
        "provider_schema_violation",
        "provider_transport_error",
        "provider_usage_invalid",
        "provider_usage_missing",
        "reserved",
    }
)
_REVIEW_PURPOSES = frozenset({"primary_review", "replacement_review"})
_CONTROLLER_SECRET_FIELDS = frozenset(
    {
        "access_token",
        "attestation_key",
        "authorization",
        "credential",
        "governance_token",
        "password",
        "private_key",
        "secret",
        "token",
    }
)


def _usage_cost_upper_bound_microusd(
    input_tokens: int, output_tokens: int, rates: ProviderCostRates
) -> int:
    numerator = (
        input_tokens * rates.input_microusd_per_million_tokens
        + output_tokens * rates.output_microusd_per_million_tokens
    )
    return (numerator + 999_999) // 1_000_000


def _budget_cost_upper_bound_microusd(budget: ProviderUsageBudget, rates: ProviderCostRates) -> int:
    remaining = budget.max_total_tokens
    if rates.input_microusd_per_million_tokens >= rates.output_microusd_per_million_tokens:
        input_tokens = min(budget.max_input_tokens, remaining)
        output_tokens = min(budget.max_output_tokens, remaining - input_tokens)
    else:
        output_tokens = min(budget.max_output_tokens, remaining)
        input_tokens = min(budget.max_input_tokens, remaining - output_tokens)
    return _usage_cost_upper_bound_microusd(input_tokens, output_tokens, rates)


_FIXED_CHILD_ENVIRONMENT = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "PYTHONNOUSERSITE": "1",
}
_FIXED_GIT_ENVIRONMENT = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "XDG_CONFIG_HOME": "/nonexistent",
    "LANG": "C",
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_GRAFT_FILE": "/dev/null",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_PROTOCOL_FROM_USER": "0",
}
_DEFAULT_GIT_EXECUTABLE = Path("/usr/bin/git")
_RESERVED_CHILD_ENVIRONMENT = frozenset(
    {
        "BASH_ENV",
        "ENV",
        "HOME",
        "LANG",
        "LC_ALL",
        "LD_PRELOAD",
        "PATH",
        "PYTHONHOME",
        "PYTHONINSPECT",
        "PYTHONNOUSERSITE",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "TMPDIR",
    }
)
_SESSION_ERROR_CODES = frozenset(
    {
        "authentication_failed",
        "credential_expired",
        "credential_revoked",
        "credential_unavailable",
        "heartbeat_unavailable",
        "session_expired",
        "session_identity_mismatch",
        "session_not_found",
        "session_stopped",
    }
)
_FATAL_INTEGRITY_CODES = frozenset(
    {
        "assignment_identity_mismatch",
        "input_bundle_binding_mismatch",
        "input_bundle_integrity_failure",
        "sensitive_worker_result",
    }
)
_OBSERVABLE_ERROR_CODES = frozenset(
    {
        *_SESSION_ERROR_CODES,
        *_FATAL_INTEGRITY_CODES,
        "adapter_decision_invalid",
        "adapter_decision_mismatch",
        "adapter_failed",
        "adapter_input_invalid",
        "adapter_input_sensitive",
        "adapter_input_too_large",
        "adapter_output_invalid",
        "adapter_output_too_large",
        "adapter_secret_exposure",
        "adapter_timeout",
        "assignment_expired",
        "assignment_not_found",
        "assignment_not_pending",
        "candidate_fetch_failed",
        "candidate_fetch_mismatch",
        "controller_result_invalid",
        "credential_recovery_exhausted",
        "input_bundle_changed",
        "invalid_assignment",
        "invalid_merge_candidate",
        "invalid_service_response",
        "isolated_verification_failed",
        "model_provider_failed",
        "model_provider_budget_exceeded",
        "model_provider_usage_invalid",
        "model_provider_usage_missing",
        "model_assignment_budget_exceeded",
        "model_usage_record_failed",
        "process_cleanup_failed",
        "process_launch_failed",
        "review_material_binary_unsupported",
        "review_material_binding_invalid",
        "review_material_encoding_unsupported",
        "review_material_metadata_too_large",
        "review_material_path_mismatch",
        "review_material_sha_mismatch",
        "review_material_timeout",
        "review_material_too_large",
        "review_material_unavailable",
        "scoped_credential_missing",
        "worker_attestor_required",
        "worker_operation_failed",
    }
)


class WorkerRuntimeError(WorkerError):
    """Stable runtime failure which contains no child or remote error text."""


@dataclass(frozen=True, slots=True)
class _ProcessResult:
    returncode: int
    stdout: bytes
    stdout_sha256: str
    stderr_sha256: str
    stdout_overflow: bool = False
    stderr_overflow: bool = False
    timed_out: bool = False


class _CommandRunner(Protocol):
    def __call__(
        self,
        command: Sequence[str],
        *,
        environment: Mapping[str, str],
        cwd: Path,
        input_bytes: bytes | None,
        timeout_seconds: float,
        stdout_limit: int,
        stderr_limit: int,
    ) -> _ProcessResult: ...


@dataclass(slots=True)
class _Capture:
    limit: int
    buffer: bytearray = field(init=False)
    total: int = field(init=False)
    hasher: Any = field(init=False)
    overflow: bool = field(init=False)

    def __post_init__(self) -> None:
        self.buffer = bytearray()
        self.total = 0
        self.hasher = hashlib.sha256()
        self.overflow = False

    def add(self, chunk: bytes) -> None:
        self.total += len(chunk)
        self.hasher.update(chunk)
        remaining = self.limit - len(self.buffer)
        if remaining > 0:
            self.buffer.extend(chunk[:remaining])
        if self.total > self.limit:
            self.overflow = True


def _run_capped_process(
    command: Sequence[str],
    *,
    environment: Mapping[str, str],
    cwd: Path,
    input_bytes: bytes | None,
    timeout_seconds: float,
    stdout_limit: int,
    stderr_limit: int,
) -> _ProcessResult:
    """Run a process without ever accumulating more than the configured caps."""

    try:
        process = subprocess.Popen(
            list(command),
            cwd=str(cwd),
            env=dict(environment),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            start_new_session=True,
            umask=0o077,
        )
    except (OSError, ValueError):
        raise WorkerRuntimeError(
            "process_launch_failed", "bounded worker process could not be started"
        ) from None

    stdout = _Capture(stdout_limit)
    stderr = _Capture(stderr_limit)
    overflow = threading.Event()
    reader_failed = threading.Event()

    def drain(stream: Any, capture: _Capture) -> None:
        try:
            while chunk := stream.read(65_536):
                capture.add(chunk)
                if capture.overflow:
                    overflow.set()
        except (OSError, ValueError):
            reader_failed.set()

    def write_input() -> None:
        try:
            assert process.stdin is not None
            if input_bytes is not None:
                process.stdin.write(input_bytes)
                process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            # Early child exit is diagnosed from its status/typed output.  The
            # exception itself may contain untrusted text and is never exposed.
            pass
        finally:
            try:
                assert process.stdin is not None
                process.stdin.close()
            except (OSError, ValueError):
                pass

    assert process.stdout is not None and process.stderr is not None
    readers = [
        threading.Thread(target=drain, args=(process.stdout, stdout), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, stderr), daemon=True),
    ]
    writer = threading.Thread(target=write_input, daemon=True)
    for reader in readers:
        reader.start()
    writer.start()

    deadline = time.monotonic() + timeout_seconds
    timed_out = False
    returncode: int | None = None
    while returncode is None:
        if overflow.is_set():
            _terminate_process_group(process, grace_seconds=0.25)
            returncode = process.returncode
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            _terminate_process_group(process, grace_seconds=0.25)
            returncode = process.returncode
            break
        try:
            returncode = process.wait(timeout=min(0.05, remaining))
        except subprocess.TimeoutExpired:
            continue

    _ensure_process_group_gone(process.pid, grace_seconds=0.1)
    # A malicious child may exit after forking descendants which keep the
    # output pipes open.  Terminate the now-orphaned process group as well.
    for reader in readers:
        reader.join(timeout=0.1)
    if any(reader.is_alive() for reader in readers):
        _terminate_process_group(process, grace_seconds=0.1)
    writer.join(timeout=0.5)
    for reader in readers:
        reader.join(timeout=0.5)
    if writer.is_alive() or any(reader.is_alive() for reader in readers) or reader_failed.is_set():
        for stream in (process.stdout, process.stderr, process.stdin):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass
        raise WorkerRuntimeError(
            "process_cleanup_failed", "bounded worker process could not be cleaned up"
        )

    if returncode is None:
        returncode = process.wait(timeout=1)
    return _ProcessResult(
        returncode=returncode,
        stdout=bytes(stdout.buffer),
        stdout_sha256=stdout.hasher.hexdigest(),
        stderr_sha256=stderr.hasher.hexdigest(),
        stdout_overflow=stdout.overflow,
        stderr_overflow=stderr.overflow,
        timed_out=timed_out,
    )


def _terminate_process_group(process: subprocess.Popen[bytes], *, grace_seconds: float) -> None:
    """Terminate and then kill the complete POSIX process group."""

    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            process.terminate()
    else:  # pragma: no cover - production deployment is Linux
        process.terminate()
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                process.kill()
        else:  # pragma: no cover - production deployment is Linux
            process.kill()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()


def _ensure_process_group_gone(process_group: int, *, grace_seconds: float) -> None:
    """Remove descendants even when their direct parent already exited."""

    if os.name != "posix":  # pragma: no cover - production deployment is Linux
        return
    try:
        os.killpg(process_group, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        return
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        try:
            os.killpg(process_group, 0)
        except ProcessLookupError:
            return
        except OSError:
            return
        time.sleep(0.01)
    try:
        os.killpg(process_group, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def _trusted_git_executable(value: Path) -> str:
    if not isinstance(value, Path) or not value.is_absolute():
        raise ValueError("Git executable must be an explicit absolute path")
    try:
        resolved = value.resolve(strict=True)
        metadata = value.lstat()
    except OSError as exc:
        raise ValueError("Git executable is unavailable") from exc
    if (
        resolved != value
        or not value.is_file()
        or metadata.st_mode & 0o022
        or not metadata.st_mode & 0o111
    ):
        raise ValueError("Git executable is not a canonical reviewed executable")
    return str(value)


class GitReviewMaterial:
    """Derive an exact, deterministic, bounded text patch for one input bundle."""

    def __init__(
        self,
        repository: Path,
        *,
        git_executable: Path = _DEFAULT_GIT_EXECUTABLE,
        max_patch_bytes: int = 1_048_576,
        command_timeout_seconds: float = 30,
        runner: _CommandRunner = _run_capped_process,
    ) -> None:
        resolved = repository.resolve()
        if not repository.is_absolute() or not resolved.is_dir():
            raise ValueError("review repository must be an existing absolute directory")
        if not 1 <= max_patch_bytes <= 16 * 1_048_576:
            raise ValueError("patch limit must be between 1 byte and 16 MiB")
        if not 0 < command_timeout_seconds <= 120:
            raise ValueError("Git command timeout must be between 0 and 120 seconds")
        self._repository = resolved
        self._git_executable = _trusted_git_executable(git_executable)
        self._max_patch_bytes = max_patch_bytes
        self._timeout = command_timeout_seconds
        self._runner = runner

    def load(
        self,
        bundle: Mapping[str, Any],
        *,
        merge_candidate: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        checkout = bundle.get("checkout")
        diff = bundle.get("diff")
        if not isinstance(checkout, Mapping) or not isinstance(diff, Mapping):
            raise WorkerRuntimeError(
                "review_material_binding_invalid", "assignment lacks exact Git review binding"
            )
        base_sha = checkout.get("base_sha")
        head_sha = checkout.get("head_sha")
        expected_paths = diff.get("changed_paths")
        if (
            not isinstance(base_sha, str)
            or not _FULL_SHA.fullmatch(base_sha)
            or not isinstance(head_sha, str)
            or not _FULL_SHA.fullmatch(head_sha)
            or not isinstance(expected_paths, list)
            or not all(isinstance(path, str) and path for path in expected_paths)
            or len(set(expected_paths)) != len(expected_paths)
        ):
            raise WorkerRuntimeError(
                "review_material_binding_invalid", "assignment lacks exact Git review binding"
            )

        material_kind = "submission"
        if merge_candidate is not None:
            target_sha = merge_candidate.get("target_sha")
            candidate_head_sha = merge_candidate.get("head_sha")
            prospective_sha = merge_candidate.get("prospective_merge_sha")
            prospective_tree_sha = merge_candidate.get("prospective_tree_sha")
            checkout_target_sha = checkout.get("target_sha")
            if (
                not isinstance(target_sha, str)
                or not _FULL_SHA.fullmatch(target_sha)
                or target_sha != checkout_target_sha
                or not isinstance(candidate_head_sha, str)
                or not _FULL_SHA.fullmatch(candidate_head_sha)
                or candidate_head_sha != head_sha
                or not isinstance(prospective_sha, str)
                or not _FULL_SHA.fullmatch(prospective_sha)
                or not isinstance(prospective_tree_sha, str)
                or not _FULL_SHA.fullmatch(prospective_tree_sha)
            ):
                raise WorkerRuntimeError(
                    "review_material_binding_invalid",
                    "merge candidate lacks an exact Git review binding",
                )
            candidate_metadata = self._git(
                "show",
                "--no-patch",
                "--format=%P%n%T",
                prospective_sha,
                limit=512,
            )
            try:
                parents_line, tree_sha = candidate_metadata.stdout.decode("ascii").splitlines()
            except (UnicodeDecodeError, ValueError):
                raise WorkerRuntimeError(
                    "review_material_sha_mismatch",
                    "merge candidate metadata is not exact",
                ) from None
            if (
                parents_line.split() != [target_sha, candidate_head_sha]
                or tree_sha != prospective_tree_sha
            ):
                raise WorkerRuntimeError(
                    "review_material_sha_mismatch",
                    "merge candidate parents or tree differ from the service binding",
                )
            base_sha = target_sha
            head_sha = prospective_sha
            material_kind = "prospective_merge"

        for commit_sha in (base_sha, head_sha):
            resolved = self._git(
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{commit_sha}^{{commit}}",
                limit=256,
            )
            if resolved.stdout.decode("ascii", errors="ignore").strip().lower() != commit_sha:
                raise WorkerRuntimeError(
                    "review_material_sha_mismatch", "repository commit binding is not exact"
                )

        common = (
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            base_sha,
            head_sha,
            "--",
        )
        names = self._git("diff", "--name-only", "-z", *common, limit=1_048_576)
        try:
            actual_paths = [item.decode("utf-8") for item in names.stdout.split(b"\0") if item]
        except UnicodeDecodeError:
            raise WorkerRuntimeError(
                "review_material_encoding_unsupported", "changed paths are not valid UTF-8"
            ) from None
        if actual_paths != expected_paths:
            raise WorkerRuntimeError(
                "review_material_path_mismatch", "repository paths differ from signed input"
            )

        numstat = self._git("diff", "--numstat", "-z", *common, limit=1_048_576)
        records = [record for record in numstat.stdout.split(b"\0") if record]
        if any(record.startswith(b"-\t-\t") for record in records):
            raise WorkerRuntimeError(
                "review_material_binary_unsupported", "binary changes require a separate reviewer"
            )

        patch = self._git(
            "diff",
            "--patch",
            "--full-index",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--unified=3",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base_sha,
            head_sha,
            "--",
            limit=self._max_patch_bytes,
            overflow_code="review_material_too_large",
        )
        try:
            text = patch.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise WorkerRuntimeError(
                "review_material_encoding_unsupported", "review patch is not valid UTF-8"
            ) from None
        return {
            "schema_version": "1",
            "format": "git-diff-text",
            "material_kind": material_kind,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "changed_paths": list(actual_paths),
            "byte_count": len(patch.stdout),
            "sha256": hashlib.sha256(patch.stdout).hexdigest(),
            "patch": text,
        }

    def _git(
        self,
        *arguments: str,
        limit: int,
        overflow_code: str = "review_material_metadata_too_large",
    ) -> _ProcessResult:
        result = self._runner(
            [
                self._git_executable,
                "--no-replace-objects",
                "-c",
                "protocol.allow=never",
                "-c",
                "protocol.ext.allow=never",
                "-c",
                "credential.helper=",
                "-c",
                "core.sshCommand=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.attributesFile=/dev/null",
                "-C",
                str(self._repository),
                *arguments,
            ],
            environment=_FIXED_GIT_ENVIRONMENT,
            cwd=self._repository,
            input_bytes=None,
            timeout_seconds=self._timeout,
            stdout_limit=limit,
            stderr_limit=16_384,
        )
        if result.timed_out:
            raise WorkerRuntimeError(
                "review_material_timeout", "exact review material could not be derived in time"
            )
        if result.stdout_overflow or result.stderr_overflow:
            raise WorkerRuntimeError(overflow_code, "exact review material exceeded its bound")
        if result.returncode != 0:
            raise WorkerRuntimeError(
                "review_material_unavailable", "exact review material could not be derived"
            )
        return result


class FreshProcessJSONAdapter:
    """Development-only subprocess adapter; not an isolation boundary.

    Active deployments must use :class:`DirectModelJSONAdapter` or a genuinely
    sandboxed sidecar.  Environment filtering cannot prevent a same-container
    child from reading files, sharing the network namespace, or escaping a
    process group.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        repository: Path,
        environment: Mapping[str, str] | None = None,
        timeout_seconds: float = 600,
        max_input_bytes: int = 2 * 1_048_576,
        max_stdout_bytes: int = 256 * 1024,
        max_stderr_bytes: int = 64 * 1024,
        max_patch_bytes: int = 1_048_576,
        git_executable: Path = _DEFAULT_GIT_EXECUTABLE,
        process_runner: _CommandRunner = _run_capped_process,
        review_material: GitReviewMaterial | None = None,
    ) -> None:
        normalized_command = tuple(command)
        if (
            not normalized_command
            or not Path(normalized_command[0]).is_absolute()
            or any(
                not isinstance(part, str) or not part or "\0" in part for part in normalized_command
            )
        ):
            raise ValueError("worker command must use an absolute executable and normalized args")
        if not 0 < timeout_seconds <= 3600:
            raise ValueError("worker timeout must be between 0 and 3600 seconds")
        for value, label, maximum in (
            (max_input_bytes, "input", 32 * 1_048_576),
            (max_stdout_bytes, "stdout", 4 * 1_048_576),
            (max_stderr_bytes, "stderr", 4 * 1_048_576),
        ):
            if not 1 <= value <= maximum:
                raise ValueError(f"worker {label} limit is outside the supported bound")
        self._command = normalized_command
        self._explicit_environment = _validated_child_environment(environment or {})
        self._secret_values = _environment_secret_values(environment or {})
        self._timeout = timeout_seconds
        self._max_input = max_input_bytes
        self._max_stdout = max_stdout_bytes
        self._max_stderr = max_stderr_bytes
        self._runner = process_runner
        self._review_material = review_material or GitReviewMaterial(
            repository,
            git_executable=git_executable,
            max_patch_bytes=max_patch_bytes,
        )

    def evaluate(self, context: WorkerContext) -> WorkerDecision:
        _reject_controller_secret_fields(context.assignment)
        _reject_controller_secret_fields(context.input_bundle)
        _reject_controller_secret_fields(context.merge_candidate)
        material = self._review_material.load(
            context.input_bundle, merge_candidate=context.merge_candidate
        )
        payload = {
            "protocol_version": "agentic-worker-context-v1",
            "assignment": _json_copy(context.assignment),
            "input_bundle": _json_copy(context.input_bundle),
            "review_material": material,
            "isolated_verification": _public_runner_result(context.isolated_verification),
            "merge_candidate": _json_copy(context.merge_candidate),
        }
        try:
            encoded = json.dumps(
                payload, allow_nan=False, separators=(",", ":"), sort_keys=True
            ).encode("utf-8")
        except (TypeError, ValueError):
            raise WorkerRuntimeError(
                "adapter_input_invalid", "worker context is not strict JSON"
            ) from None
        if len(encoded) > self._max_input:
            raise WorkerRuntimeError(
                "adapter_input_too_large", "worker context exceeded its input bound"
            )

        with tempfile.TemporaryDirectory(prefix="agentic-worker-") as temporary:
            temporary_path = Path(temporary)
            environment = {
                **_FIXED_CHILD_ENVIRONMENT,
                **self._explicit_environment,
                "HOME": str(temporary_path),
                "TMPDIR": str(temporary_path),
            }
            result = self._runner(
                self._command,
                environment=environment,
                cwd=temporary_path,
                input_bytes=encoded,
                timeout_seconds=self._timeout,
                stdout_limit=self._max_stdout,
                stderr_limit=self._max_stderr,
            )

        if result.timed_out:
            raise WorkerRuntimeError("adapter_timeout", "worker process exceeded its deadline")
        if result.stdout_overflow or result.stderr_overflow:
            raise WorkerRuntimeError(
                "adapter_output_too_large", "worker process exceeded its output bound"
            )
        if result.returncode != 0:
            raise WorkerRuntimeError("adapter_failed", "worker process failed closed")
        if any(secret and secret in result.stdout for secret in self._secret_values):
            raise WorkerRuntimeError(
                "adapter_secret_exposure", "worker process output contained protected material"
            )
        return _decode_decision(result.stdout, context.assignment, context.input_bundle)


@dataclass(frozen=True, slots=True, repr=False)
class ProviderUsageEvent:
    """Durable-sink-ready, allowlisted accounting evidence for one model call.

    ``accounted_*`` values are the component-wise maximum of response usage
    and the complete write-ahead call reservation.  Reservations are never
    refunded, so assignment totals remain fail-closed across concurrency,
    ambiguous failures, and process crashes.
    """

    assignment_id: str
    submission_id: str
    purpose: str
    call_id: str
    provider: str
    model: str
    outcome: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cost_upper_bound_microusd: int | None
    accounted_input_tokens: int
    accounted_output_tokens: int
    accounted_total_tokens: int
    accounted_cost_microusd: int
    assignment_accounted_input_tokens: int
    assignment_accounted_output_tokens: int
    assignment_accounted_total_tokens: int
    assignment_accounted_cost_microusd: int
    assignment_budget_input_tokens: int
    assignment_budget_output_tokens: int
    assignment_budget_total_tokens: int
    assignment_budget_cost_microusd: int
    input_rate_microusd_per_million_tokens: int
    output_rate_microusd_per_million_tokens: int
    provider_response_id: str | None = None
    request_id: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.assignment_id, str)
            or not _USAGE_BINDING_ID.fullmatch(self.assignment_id)
            or not isinstance(self.submission_id, str)
            or not _USAGE_BINDING_ID.fullmatch(self.submission_id)
            or not isinstance(self.purpose, str)
            or not _SAFE_OPERATION.fullmatch(self.purpose)
            or not isinstance(self.call_id, str)
            or not _USAGE_RECORD_ID.fullmatch(self.call_id)
            or not isinstance(self.provider, str)
            or not _USAGE_PROVIDER.fullmatch(self.provider)
            or not isinstance(self.model, str)
            or not _USAGE_MODEL.fullmatch(self.model)
            or self.outcome not in _USAGE_OUTCOMES
        ):
            raise ValueError("provider usage event identity is invalid")
        actual = (
            self.input_tokens,
            self.output_tokens,
            self.total_tokens,
            self.cost_upper_bound_microusd,
        )
        if any(value is None for value in actual) and not all(value is None for value in actual):
            raise ValueError("provider usage event actual counts are incomplete")
        integer_values = (
            self.accounted_input_tokens,
            self.accounted_output_tokens,
            self.accounted_total_tokens,
            self.accounted_cost_microusd,
            self.assignment_accounted_input_tokens,
            self.assignment_accounted_output_tokens,
            self.assignment_accounted_total_tokens,
            self.assignment_accounted_cost_microusd,
            self.assignment_budget_input_tokens,
            self.assignment_budget_output_tokens,
            self.assignment_budget_total_tokens,
            self.assignment_budget_cost_microusd,
            self.input_rate_microusd_per_million_tokens,
            self.output_rate_microusd_per_million_tokens,
            *(value for value in actual if value is not None),
        )
        if any(
            not isinstance(value, int) or isinstance(value, bool) or value < 0
            for value in integer_values
        ):
            raise ValueError("provider usage event counts are invalid")
        if (
            self.accounted_input_tokens == 0
            or self.accounted_output_tokens == 0
            or self.accounted_total_tokens == 0
            or self.accounted_cost_microusd == 0
            or self.assignment_budget_input_tokens == 0
            or self.assignment_budget_output_tokens == 0
            or self.assignment_budget_total_tokens == 0
            or self.assignment_budget_cost_microusd == 0
            or self.input_rate_microusd_per_million_tokens == 0
            or self.output_rate_microusd_per_million_tokens == 0
        ):
            raise ValueError("provider usage event rates are invalid")
        try:
            assignment_budget = ProviderUsageBudget(
                max_input_tokens=self.assignment_budget_input_tokens,
                max_output_tokens=self.assignment_budget_output_tokens,
                max_total_tokens=self.assignment_budget_total_tokens,
                max_cost_microusd=self.assignment_budget_cost_microusd,
            )
            rates = ProviderCostRates(
                input_microusd_per_million_tokens=(self.input_rate_microusd_per_million_tokens),
                output_microusd_per_million_tokens=(self.output_rate_microusd_per_million_tokens),
            )
        except ValueError:
            raise ValueError("provider usage event budget profile is invalid") from None
        if self.input_tokens is not None:
            if self.total_tokens != self.input_tokens + self.output_tokens:  # type: ignore[operator]
                raise ValueError("provider usage event total is inconsistent")
            if (
                self.accounted_input_tokens < self.input_tokens
                or self.accounted_output_tokens < self.output_tokens  # type: ignore[operator]
                or self.accounted_total_tokens < self.total_tokens
                or self.accounted_cost_microusd < self.cost_upper_bound_microusd  # type: ignore[operator]
            ):
                raise ValueError("provider usage event accounting is inconsistent")
            if self.cost_upper_bound_microusd != _usage_cost_upper_bound_microusd(
                self.input_tokens,
                self.output_tokens,  # type: ignore[arg-type]
                rates,
            ):
                raise ValueError("provider usage event cost is inconsistent")
        if (
            self.assignment_accounted_input_tokens < self.accounted_input_tokens
            or self.assignment_accounted_output_tokens < self.accounted_output_tokens
            or self.assignment_accounted_total_tokens < self.accounted_total_tokens
            or self.assignment_accounted_cost_microusd < self.accounted_cost_microusd
        ):
            raise ValueError("provider usage event assignment totals are inconsistent")
        if self.outcome == "reserved" and (
            any(value is not None for value in actual)
            or self.provider_response_id is not None
            or self.request_id is not None
        ):
            raise ValueError("provider usage reservation contains response data")
        if self.outcome == "reserved" and _event_assignment_totals(self).exceeds(assignment_budget):
            raise ValueError("provider usage reservation exceeds assignment budget")
        for identifier in (self.provider_response_id, self.request_id):
            if identifier is not None and (
                not isinstance(identifier, str) or not _USAGE_RECORD_ID.fullmatch(identifier)
            ):
                raise ValueError("provider usage event request identity is invalid")

    def as_dict(self) -> Mapping[str, Any]:
        return {
            "event": "model_provider_usage",
            "assignment_id": self.assignment_id,
            "submission_id": self.submission_id,
            "purpose": self.purpose,
            "call_id": self.call_id,
            "provider": self.provider,
            "model": self.model,
            "outcome": self.outcome,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cost_upper_bound_microusd": self.cost_upper_bound_microusd,
            "accounted_input_tokens": self.accounted_input_tokens,
            "accounted_output_tokens": self.accounted_output_tokens,
            "accounted_total_tokens": self.accounted_total_tokens,
            "accounted_cost_microusd": self.accounted_cost_microusd,
            "assignment_accounted_input_tokens": (self.assignment_accounted_input_tokens),
            "assignment_accounted_output_tokens": (self.assignment_accounted_output_tokens),
            "assignment_accounted_total_tokens": (self.assignment_accounted_total_tokens),
            "assignment_accounted_cost_microusd": (self.assignment_accounted_cost_microusd),
            "assignment_budget_input_tokens": self.assignment_budget_input_tokens,
            "assignment_budget_output_tokens": self.assignment_budget_output_tokens,
            "assignment_budget_total_tokens": self.assignment_budget_total_tokens,
            "assignment_budget_cost_microusd": self.assignment_budget_cost_microusd,
            "input_rate_microusd_per_million_tokens": (self.input_rate_microusd_per_million_tokens),
            "output_rate_microusd_per_million_tokens": (
                self.output_rate_microusd_per_million_tokens
            ),
            "provider_response_id": self.provider_response_id,
            "request_id": self.request_id,
        }

    def __repr__(self) -> str:
        return f"ProviderUsageEvent({self.as_dict()!r})"


ProviderUsageSink = Callable[[ProviderUsageEvent], None]


class _UsageLedgerBudgetExceeded(ValueError):
    pass


class FsyncJSONLUsageSink:
    """Cross-process write-ahead accounting in an owner-only durable ledger."""

    def __init__(self, path: Path) -> None:
        if (
            not isinstance(path, Path)
            or not path.is_absolute()
            or not path.name
            or path.parent.resolve() != path.parent
        ):
            raise ValueError("usage ledger path must be an absolute canonical path")
        if not path.parent.is_dir():
            raise ValueError("usage ledger parent must already exist")
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise ValueError("usage ledger requires a POSIX no-follow filesystem")
        self._path = path
        self._lock = threading.Lock()
        self._create_verified()

    def __repr__(self) -> str:
        return "FsyncJSONLUsageSink()"

    def __call__(self, event: ProviderUsageEvent) -> None:
        self.settle_call(event)

    def reserve_call(
        self,
        *,
        call_id: str,
        assignment_id: str,
        submission_id: str,
        purpose: str,
        provider: str,
        model: str,
        call_budget: ProviderUsageBudget,
        assignment_budget: ProviderUsageBudget,
        cost_rates: ProviderCostRates,
    ) -> ProviderUsageEvent:
        """Atomically admit and fsync a full-call reservation before network I/O."""

        if (
            not isinstance(call_budget, ProviderUsageBudget)
            or not isinstance(assignment_budget, ProviderUsageBudget)
            or not isinstance(cost_rates, ProviderCostRates)
        ):
            raise ValueError("usage reservation configuration is invalid")
        if _budget_cost_upper_bound_microusd(call_budget, cost_rates) > (
            call_budget.max_cost_microusd
        ):
            raise ValueError("usage reservation cost bound is invalid")
        with self._lock:
            parent_fd, file_fd = self._open_transaction()
            try:
                state = self._read_ledger(file_fd)
                key = (assignment_id, submission_id)
                current = state.totals.get(key, _UsageTotals())
                candidate = current.add_budget(call_budget)
                if candidate.exceeds(assignment_budget):
                    raise _UsageLedgerBudgetExceeded("assignment model budget is exhausted")
                event = ProviderUsageEvent(
                    assignment_id=assignment_id,
                    submission_id=submission_id,
                    purpose=purpose,
                    call_id=call_id,
                    provider=provider,
                    model=model,
                    outcome="reserved",
                    input_tokens=None,
                    output_tokens=None,
                    total_tokens=None,
                    cost_upper_bound_microusd=None,
                    accounted_input_tokens=call_budget.max_input_tokens,
                    accounted_output_tokens=call_budget.max_output_tokens,
                    accounted_total_tokens=call_budget.max_total_tokens,
                    accounted_cost_microusd=call_budget.max_cost_microusd,
                    assignment_accounted_input_tokens=candidate.input_tokens,
                    assignment_accounted_output_tokens=candidate.output_tokens,
                    assignment_accounted_total_tokens=candidate.total_tokens,
                    assignment_accounted_cost_microusd=candidate.cost_microusd,
                    assignment_budget_input_tokens=assignment_budget.max_input_tokens,
                    assignment_budget_output_tokens=assignment_budget.max_output_tokens,
                    assignment_budget_total_tokens=assignment_budget.max_total_tokens,
                    assignment_budget_cost_microusd=assignment_budget.max_cost_microusd,
                    input_rate_microusd_per_million_tokens=(
                        cost_rates.input_microusd_per_million_tokens
                    ),
                    output_rate_microusd_per_million_tokens=(
                        cost_rates.output_microusd_per_million_tokens
                    ),
                )
                self._apply_event(state, event)
                self._append_event(parent_fd, file_fd, event)
                return event
            finally:
                os.close(file_fd)
                os.close(parent_fd)

    def settle_call(self, event: ProviderUsageEvent) -> ProviderUsageEvent:
        """Append one idempotence-checked settlement without refunding reservation."""

        if not isinstance(event, ProviderUsageEvent) or event.outcome == "reserved":
            raise ValueError("usage ledger accepts only typed settlements")
        with self._lock:
            parent_fd, file_fd = self._open_transaction()
            try:
                state = self._read_ledger(file_fd)
                call = state.calls.get(event.call_id)
                if call is None or call.settled:
                    raise ValueError("usage settlement has no unique reservation")
                reservation = call.reservation
                self._verify_settlement_binding(event, reservation)
                actual = _UsageTotals(
                    event.input_tokens or 0,
                    event.output_tokens or 0,
                    event.total_tokens or 0,
                    event.cost_upper_bound_microusd or 0,
                )
                reserved = _event_accounted_totals(reservation)
                accounted = reserved.component_max(actual)
                delta = accounted.subtract(reserved)
                key = (event.assignment_id, event.submission_id)
                candidate = state.totals[key].add(delta)
                recorded = replace(
                    event,
                    accounted_input_tokens=accounted.input_tokens,
                    accounted_output_tokens=accounted.output_tokens,
                    accounted_total_tokens=accounted.total_tokens,
                    accounted_cost_microusd=accounted.cost_microusd,
                    assignment_accounted_input_tokens=candidate.input_tokens,
                    assignment_accounted_output_tokens=candidate.output_tokens,
                    assignment_accounted_total_tokens=candidate.total_tokens,
                    assignment_accounted_cost_microusd=candidate.cost_microusd,
                )
                self._apply_event(state, recorded)
                self._append_event(parent_fd, file_fd, recorded)
                return recorded
            finally:
                os.close(file_fd)
                os.close(parent_fd)

    def replay_assignment_totals(self) -> Mapping[tuple[str, str], _UsageTotals]:
        """Verify the complete ledger and recover fail-closed assignment totals."""

        with self._lock:
            return self._read_assignment_totals()

    def _read_assignment_totals(self) -> dict[tuple[str, str], _UsageTotals]:
        parent_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
        parent_fd = os.open(self._path.parent, parent_flags)
        file_fd: int | None = None
        try:
            self._verify_parent(parent_fd)
            file_fd = os.open(
                self._path.name,
                os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                dir_fd=parent_fd,
            )
            self._verify_file(file_fd)
            fcntl.flock(file_fd, fcntl.LOCK_SH)
            return dict(self._read_ledger(file_fd).totals)
        finally:
            if file_fd is not None:
                os.close(file_fd)
            os.close(parent_fd)

    def _open_transaction(self) -> tuple[int, int]:
        parent_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
        parent_fd = os.open(self._path.parent, parent_flags)
        file_fd: int | None = None
        try:
            self._verify_parent(parent_fd)
            file_fd = os.open(
                self._path.name,
                os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                dir_fd=parent_fd,
            )
            self._verify_file(file_fd)
            fcntl.flock(file_fd, fcntl.LOCK_EX)
            if os.fstat(file_fd).st_size > _MAX_USAGE_LEDGER_BYTES:
                raise ValueError("usage ledger exceeds its replay byte limit")
            return parent_fd, file_fd
        except Exception:
            if file_fd is not None:
                os.close(file_fd)
            os.close(parent_fd)
            raise

    def _read_ledger(self, file_fd: int) -> _UsageLedgerState:
        if os.fstat(file_fd).st_size > _MAX_USAGE_LEDGER_BYTES:
            raise ValueError("usage ledger exceeds its replay byte limit")
        os.lseek(file_fd, 0, os.SEEK_SET)
        state = _UsageLedgerState()
        with os.fdopen(os.dup(file_fd), "rb") as handle:
            record_count = 0
            while True:
                line = handle.readline(32_769)
                if not line:
                    break
                record_count += 1
                if (
                    record_count > _MAX_USAGE_LEDGER_RECORDS
                    or len(line) > 32_768
                    or not line.endswith(b"\n")
                ):
                    raise ValueError("usage ledger contains an invalid record boundary")
                self._apply_event(state, self._decode_record(line[:-1]))
        return state

    @classmethod
    def _apply_event(cls, state: _UsageLedgerState, event: ProviderUsageEvent) -> None:
        key = (event.assignment_id, event.submission_id)
        candidate = _event_assignment_totals(event)
        if event.outcome == "reserved":
            if event.call_id in state.calls:
                raise ValueError("usage ledger call identity is not unique")
            profile = state.profiles.get(key)
            if profile is not None and not cls._same_reservation_profile(event, profile):
                raise ValueError("usage ledger assignment profile changed")
            current = state.totals.get(key, _UsageTotals())
            if candidate != current.add(_event_accounted_totals(event)):
                raise ValueError("usage ledger reservation total is invalid")
            if candidate.exceeds(_event_assignment_budget(event)):
                raise ValueError("usage ledger reservation exceeds assignment budget")
            state.totals[key] = candidate
            state.profiles.setdefault(key, event)
            state.calls[event.call_id] = _UsageLedgerCall(event)
            return

        call = state.calls.get(event.call_id)
        if call is None or call.settled:
            raise ValueError("usage ledger settlement has no unique reservation")
        cls._verify_settlement_binding(event, call.reservation)
        actual = _UsageTotals(
            event.input_tokens or 0,
            event.output_tokens or 0,
            event.total_tokens or 0,
            event.cost_upper_bound_microusd or 0,
        )
        reserved = _event_accounted_totals(call.reservation)
        accounted = reserved.component_max(actual)
        if _event_accounted_totals(event) != accounted:
            raise ValueError("usage ledger settlement accounting is invalid")
        expected = state.totals[key].add(accounted.subtract(reserved))
        if candidate != expected:
            raise ValueError("usage ledger settlement total is invalid")
        state.totals[key] = candidate
        call.settled = True

    @staticmethod
    def _same_reservation_profile(left: ProviderUsageEvent, right: ProviderUsageEvent) -> bool:
        return (
            left.purpose == right.purpose
            and left.provider == right.provider
            and left.model == right.model
            and _event_accounted_totals(left) == _event_accounted_totals(right)
            and _event_assignment_budget(left) == _event_assignment_budget(right)
            and left.input_rate_microusd_per_million_tokens
            == right.input_rate_microusd_per_million_tokens
            and left.output_rate_microusd_per_million_tokens
            == right.output_rate_microusd_per_million_tokens
        )

    @staticmethod
    def _verify_settlement_binding(
        event: ProviderUsageEvent, reservation: ProviderUsageEvent
    ) -> None:
        if (
            event.call_id != reservation.call_id
            or event.assignment_id != reservation.assignment_id
            or event.submission_id != reservation.submission_id
            or event.purpose != reservation.purpose
            or event.provider != reservation.provider
            or event.model != reservation.model
            or _event_assignment_budget(event) != _event_assignment_budget(reservation)
            or event.input_rate_microusd_per_million_tokens
            != reservation.input_rate_microusd_per_million_tokens
            or event.output_rate_microusd_per_million_tokens
            != reservation.output_rate_microusd_per_million_tokens
        ):
            raise ValueError("usage settlement binding is invalid")

    @staticmethod
    def _append_event(parent_fd: int, file_fd: int, event: ProviderUsageEvent) -> None:
        payload = event.as_dict()
        canonical_payload = json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        record = {
            **payload,
            "event_id": f"sha256:{hashlib.sha256(canonical_payload).hexdigest()}",
        }
        line = (
            json.dumps(
                record,
                allow_nan=False,
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            + b"\n"
        )
        if len(line) > 32_768:
            raise ValueError("usage ledger record exceeds its byte limit")
        view = memoryview(line)
        while view:
            written = os.write(file_fd, view)
            if written <= 0:
                raise OSError("usage ledger append failed")
            view = view[written:]
        os.fsync(file_fd)
        os.fsync(parent_fd)

    @staticmethod
    def _decode_record(line: bytes) -> ProviderUsageEvent:
        invalid = False
        try:
            record = json.loads(
                line.decode("utf-8", errors="strict"),
                object_pairs_hook=_unique_json_object,
                parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
            )
        except (UnicodeError, ValueError, TypeError):
            invalid = True
        expected_fields = {
            "event_id",
            "event",
            "assignment_id",
            "submission_id",
            "purpose",
            "call_id",
            "provider",
            "model",
            "outcome",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cost_upper_bound_microusd",
            "accounted_input_tokens",
            "accounted_output_tokens",
            "accounted_total_tokens",
            "accounted_cost_microusd",
            "assignment_accounted_input_tokens",
            "assignment_accounted_output_tokens",
            "assignment_accounted_total_tokens",
            "assignment_accounted_cost_microusd",
            "assignment_budget_input_tokens",
            "assignment_budget_output_tokens",
            "assignment_budget_total_tokens",
            "assignment_budget_cost_microusd",
            "input_rate_microusd_per_million_tokens",
            "output_rate_microusd_per_million_tokens",
            "provider_response_id",
            "request_id",
        }
        if invalid or not isinstance(record, dict) or set(record) != expected_fields:
            raise ValueError("usage ledger contains invalid JSON")
        event_id = record.pop("event_id")
        canonical = json.dumps(
            record,
            allow_nan=False,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        if (
            not isinstance(event_id, str)
            or event_id != f"sha256:{hashlib.sha256(canonical).hexdigest()}"
            or record.pop("event") != "model_provider_usage"
        ):
            raise ValueError("usage ledger content address is invalid")
        event_is_invalid = False
        try:
            event = ProviderUsageEvent(**record)
        except (TypeError, ValueError):
            event_is_invalid = True
        if event_is_invalid:
            raise ValueError("usage ledger event is invalid")
        return event

    @staticmethod
    def _verify_parent(parent_fd: int) -> None:
        parent_status = os.fstat(parent_fd)
        if (
            not stat.S_ISDIR(parent_status.st_mode)
            or parent_status.st_uid != os.geteuid()
            or parent_status.st_mode & 0o022
        ):
            raise ValueError("usage ledger parent is not service-owner controlled")

    @staticmethod
    def _verify_file(file_fd: int) -> None:
        file_status = os.fstat(file_fd)
        if (
            not stat.S_ISREG(file_status.st_mode)
            or file_status.st_uid != os.geteuid()
            or file_status.st_mode & 0o077
            or file_status.st_nlink != 1
        ):
            raise ValueError("usage ledger is not an owner-only regular file")

    def _create_verified(self) -> None:
        parent_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
        parent_fd = os.open(self._path.parent, parent_flags)
        file_fd: int | None = None
        try:
            self._verify_parent(parent_fd)
            file_flags = (
                os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            )
            file_fd = os.open(
                self._path.name,
                file_flags,
                0o600,
                dir_fd=parent_fd,
            )
            self._verify_file(file_fd)
            fcntl.flock(file_fd, fcntl.LOCK_EX)
            os.fsync(file_fd)
            os.fsync(parent_fd)
        finally:
            if file_fd is not None:
                os.close(file_fd)
            os.close(parent_fd)


@dataclass(frozen=True, slots=True)
class _UsageTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_microusd: int = 0

    def add_budget(self, budget: ProviderUsageBudget) -> _UsageTotals:
        return _UsageTotals(
            input_tokens=self.input_tokens + budget.max_input_tokens,
            output_tokens=self.output_tokens + budget.max_output_tokens,
            total_tokens=self.total_tokens + budget.max_total_tokens,
            cost_microusd=self.cost_microusd + budget.max_cost_microusd,
        )

    def add(self, other: _UsageTotals) -> _UsageTotals:
        return _UsageTotals(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            cost_microusd=self.cost_microusd + other.cost_microusd,
        )

    def subtract(self, other: _UsageTotals) -> _UsageTotals:
        result = _UsageTotals(
            input_tokens=self.input_tokens - other.input_tokens,
            output_tokens=self.output_tokens - other.output_tokens,
            total_tokens=self.total_tokens - other.total_tokens,
            cost_microusd=self.cost_microusd - other.cost_microusd,
        )
        if (
            min(
                result.input_tokens,
                result.output_tokens,
                result.total_tokens,
                result.cost_microusd,
            )
            < 0
        ):
            raise ValueError("usage accounting subtraction is invalid")
        return result

    def component_max(self, other: _UsageTotals) -> _UsageTotals:
        return _UsageTotals(
            input_tokens=max(self.input_tokens, other.input_tokens),
            output_tokens=max(self.output_tokens, other.output_tokens),
            total_tokens=max(self.total_tokens, other.total_tokens),
            cost_microusd=max(self.cost_microusd, other.cost_microusd),
        )

    def exceeds(self, budget: ProviderUsageBudget) -> bool:
        return (
            self.input_tokens > budget.max_input_tokens
            or self.output_tokens > budget.max_output_tokens
            or self.total_tokens > budget.max_total_tokens
            or self.cost_microusd > budget.max_cost_microusd
        )


@dataclass(slots=True)
class _UsageLedgerCall:
    reservation: ProviderUsageEvent
    settled: bool = False


@dataclass(slots=True)
class _UsageLedgerState:
    totals: dict[tuple[str, str], _UsageTotals] = field(default_factory=dict)
    profiles: dict[tuple[str, str], ProviderUsageEvent] = field(default_factory=dict)
    calls: dict[str, _UsageLedgerCall] = field(default_factory=dict)


def _event_accounted_totals(event: ProviderUsageEvent) -> _UsageTotals:
    return _UsageTotals(
        event.accounted_input_tokens,
        event.accounted_output_tokens,
        event.accounted_total_tokens,
        event.accounted_cost_microusd,
    )


def _event_assignment_totals(event: ProviderUsageEvent) -> _UsageTotals:
    return _UsageTotals(
        event.assignment_accounted_input_tokens,
        event.assignment_accounted_output_tokens,
        event.assignment_accounted_total_tokens,
        event.assignment_accounted_cost_microusd,
    )


def _event_assignment_budget(event: ProviderUsageEvent) -> ProviderUsageBudget:
    return ProviderUsageBudget(
        max_input_tokens=event.assignment_budget_input_tokens,
        max_output_tokens=event.assignment_budget_output_tokens,
        max_total_tokens=event.assignment_budget_total_tokens,
        max_cost_microusd=event.assignment_budget_cost_microusd,
    )


class DirectModelJSONAdapter:
    """Call a stateless provider API and account for every production call."""

    def __init__(
        self,
        provider: JSONModelProvider | UsageJSONModelProvider,
        *,
        repository: Path,
        assignment_budget: ProviderUsageBudget | None = None,
        usage_event_sink: ProviderUsageSink | None = None,
        strict_usage: bool = True,
        allow_non_durable_test_usage_sink: bool = False,
        allow_legacy_without_usage_for_tests: bool = False,
        git_executable: Path = _DEFAULT_GIT_EXECUTABLE,
        review_material: GitReviewMaterial | None = None,
    ) -> None:
        if (
            not isinstance(strict_usage, bool)
            or not isinstance(allow_non_durable_test_usage_sink, bool)
            or not isinstance(allow_legacy_without_usage_for_tests, bool)
        ):
            raise ValueError("strict usage mode must be explicit")
        if strict_usage == allow_legacy_without_usage_for_tests:
            raise ValueError("legacy no-usage mode is test-only and must be explicit")
        self._strict_usage = strict_usage
        if strict_usage:
            if not callable(getattr(provider, "generate_json_result", None)):
                raise ValueError("strict direct model provider must implement generate_json_result")
            call_budget = getattr(provider, "call_budget", None)
            cost_rates = getattr(provider, "cost_rates", None)
            provider_name = getattr(provider, "provider_name", None)
            model = getattr(provider, "model", None)
            if (
                not isinstance(call_budget, ProviderUsageBudget)
                or not isinstance(cost_rates, ProviderCostRates)
                or not isinstance(assignment_budget, ProviderUsageBudget)
                or not callable(usage_event_sink)
                or (
                    not isinstance(usage_event_sink, FsyncJSONLUsageSink)
                    and not allow_non_durable_test_usage_sink
                )
                or not isinstance(provider_name, str)
                or not _USAGE_PROVIDER.fullmatch(provider_name)
                or not isinstance(model, str)
                or not _USAGE_MODEL.fullmatch(model)
            ):
                raise ValueError("strict direct model usage configuration is invalid")
            if _UsageTotals().add_budget(call_budget).exceeds(assignment_budget):
                raise ValueError("assignment model budget cannot fund one bounded call")
            if _budget_cost_upper_bound_microusd(call_budget, cost_rates) > (
                call_budget.max_cost_microusd
            ):
                raise ValueError("provider call cost budget is inconsistent")
            self._call_budget = call_budget
            self._cost_rates = cost_rates
            self._assignment_budget = assignment_budget
            self._usage_event_sink = usage_event_sink
            self._provider_name = provider_name
            self._model = model
        else:
            if not callable(getattr(provider, "generate_json", None)):
                raise ValueError("direct model provider must implement generate_json")
            self._call_budget = None
            self._cost_rates = None
            self._assignment_budget = None
            self._usage_event_sink = None
            self._provider_name = None
            self._model = None
        self._provider = provider
        self._review_material = review_material or GitReviewMaterial(
            repository, git_executable=git_executable
        )
        self._usage_lock = threading.Lock()
        self._assignment_usage: dict[tuple[str, str], _UsageTotals] = {}
        if self._strict_usage and isinstance(self._usage_event_sink, FsyncJSONLUsageSink):
            self._assignment_usage.update(self._usage_event_sink.replay_assignment_totals())

    def evaluate(self, context: WorkerContext) -> WorkerDecision:
        _reject_controller_secret_fields(context.assignment)
        _reject_controller_secret_fields(context.input_bundle)
        _reject_controller_secret_fields(context.merge_candidate)
        payload = {
            "protocol_version": "agentic-worker-context-v1",
            "assignment": _json_copy(context.assignment),
            "input_bundle": _json_copy(context.input_bundle),
            "review_material": self._review_material.load(
                context.input_bundle, merge_candidate=context.merge_candidate
            ),
            "isolated_verification": _public_runner_result(context.isolated_verification),
            "merge_candidate": _json_copy(context.merge_candidate),
        }
        schema = _decision_schema(context.assignment, context.input_bundle)
        if self._strict_usage:
            output = self._evaluate_with_usage(context, payload=payload, schema=schema)
        else:
            try:
                output = self._provider.generate_json(context=payload, schema=schema)
            except ModelProviderError:
                raise WorkerRuntimeError(
                    "model_provider_failed", "direct model provider failed closed"
                ) from None
            except Exception:
                raise WorkerRuntimeError(
                    "model_provider_failed", "direct model provider failed closed"
                ) from None
        if not isinstance(output, bytes):
            raise WorkerRuntimeError(
                "adapter_output_invalid", "direct model provider returned invalid output"
            )
        return _decode_decision(output, context.assignment, context.input_bundle)

    def _evaluate_with_usage(
        self,
        context: WorkerContext,
        *,
        payload: Mapping[str, Any],
        schema: Mapping[str, Any],
    ) -> bytes:
        assignment_id, submission_id, purpose = _model_usage_binding(context)
        key = (assignment_id, submission_id)
        call_id = self._reserve_assignment_budget(
            key,
            assignment_id=assignment_id,
            submission_id=submission_id,
            purpose=purpose,
        )
        provider_error: ModelProviderError | None = None
        unexpected_error = False
        result: object = None
        try:
            result = self._provider.generate_json_result(context=payload, schema=schema)  # type: ignore[attr-defined]
        except ModelProviderError as error:
            provider_error = error
        except Exception:
            unexpected_error = True

        if provider_error is not None:
            usage = provider_error.usage
            if self._usage_matches_provider(usage):
                totals = self._settle_assignment_budget(key, usage)
                call_exceeded = self._usage_exceeds_call_budget(usage)
                outcome = (
                    "provider_budget_exceeded"
                    if call_exceeded
                    else _safe_usage_outcome(provider_error.code)
                )
                event = self._usage_event(
                    assignment_id,
                    submission_id,
                    purpose,
                    call_id=call_id,
                    outcome=outcome,
                    usage=usage,
                    totals=totals,
                )
                recorded = self._emit_usage(event, key=key)
                totals = _event_assignment_totals(recorded)
                if totals.exceeds(self._assignment_budget_required()):
                    raise WorkerRuntimeError(
                        "model_assignment_budget_exceeded",
                        "assignment model budget was exceeded",
                    )
            else:
                outcome = (
                    "provider_usage_invalid"
                    if usage is not None
                    else _safe_usage_outcome(provider_error.code)
                )
                self._emit_reserved_usage(
                    assignment_id,
                    submission_id,
                    purpose,
                    call_id=call_id,
                    key=key,
                    outcome=outcome,
                )
            provider_code = (
                "provider_budget_exceeded"
                if self._usage_matches_provider(provider_error.usage)
                and self._usage_exceeds_call_budget(provider_error.usage)
                else provider_error.code
            )
            code = {
                "provider_budget_exceeded": "model_provider_budget_exceeded",
                "provider_usage_invalid": "model_provider_usage_invalid",
                "provider_usage_missing": "model_provider_usage_missing",
            }.get(provider_code, "model_provider_failed")
            raise WorkerRuntimeError(code, "direct model provider failed closed")

        if unexpected_error:
            self._emit_reserved_usage(
                assignment_id,
                submission_id,
                purpose,
                call_id=call_id,
                key=key,
                outcome="provider_failed",
            )
            raise WorkerRuntimeError("model_provider_failed", "direct model provider failed closed")

        if isinstance(result, bytes):
            self._emit_reserved_usage(
                assignment_id,
                submission_id,
                purpose,
                call_id=call_id,
                key=key,
                outcome="provider_usage_missing",
            )
            raise WorkerRuntimeError(
                "model_provider_usage_missing",
                "direct model provider omitted usage evidence",
            )
        if not isinstance(result, ModelProviderResult) or not self._usage_matches_provider(
            result.usage
        ):
            self._emit_reserved_usage(
                assignment_id,
                submission_id,
                purpose,
                call_id=call_id,
                key=key,
                outcome="provider_usage_invalid",
            )
            raise WorkerRuntimeError(
                "model_provider_usage_invalid",
                "direct model provider returned invalid usage evidence",
            )
        totals = self._settle_assignment_budget(key, result.usage)
        call_exceeded = self._usage_exceeds_call_budget(result.usage)
        assignment_exceeded = totals.exceeds(self._assignment_budget_required())
        outcome = (
            "assignment_budget_exceeded"
            if assignment_exceeded
            else "provider_budget_exceeded"
            if call_exceeded
            else "completed"
        )
        recorded = self._emit_usage(
            self._usage_event(
                assignment_id,
                submission_id,
                purpose,
                call_id=call_id,
                outcome=outcome,
                usage=result.usage,
                totals=totals,
            ),
            key=key,
        )
        totals = _event_assignment_totals(recorded)
        assignment_exceeded = totals.exceeds(self._assignment_budget_required())
        if assignment_exceeded:
            raise WorkerRuntimeError(
                "model_assignment_budget_exceeded", "assignment model budget was exceeded"
            )
        if call_exceeded:
            raise WorkerRuntimeError(
                "model_provider_budget_exceeded", "provider call budget was exceeded"
            )
        return result.json_bytes

    def _reserve_assignment_budget(
        self,
        key: tuple[str, str],
        *,
        assignment_id: str,
        submission_id: str,
        purpose: str,
    ) -> str:
        call_budget = self._call_budget_required()
        assignment_budget = self._assignment_budget_required()
        call_id = f"call:{uuid4()}"
        sink = self._usage_event_sink
        if isinstance(sink, FsyncJSONLUsageSink):
            try:
                reservation = sink.reserve_call(
                    call_id=call_id,
                    assignment_id=assignment_id,
                    submission_id=submission_id,
                    purpose=purpose,
                    provider=self._provider_name_required(),
                    model=self._model_required(),
                    call_budget=call_budget,
                    assignment_budget=assignment_budget,
                    cost_rates=self._cost_rates_required(),
                )
            except _UsageLedgerBudgetExceeded:
                raise WorkerRuntimeError(
                    "model_assignment_budget_exceeded",
                    "assignment model budget is exhausted",
                ) from None
            except Exception:
                raise WorkerRuntimeError(
                    "model_usage_record_failed",
                    "model usage reservation could not be durably recorded",
                ) from None
            with self._usage_lock:
                self._assignment_usage[key] = _event_assignment_totals(reservation)
            return call_id
        with self._usage_lock:
            current = self._assignment_usage.get(key, _UsageTotals())
            reserved = current.add_budget(call_budget)
            if reserved.exceeds(assignment_budget):
                raise WorkerRuntimeError(
                    "model_assignment_budget_exceeded",
                    "assignment model budget is exhausted",
                )
            self._assignment_usage[key] = reserved
        return call_id

    def _settle_assignment_budget(
        self, key: tuple[str, str], usage: ModelProviderUsage
    ) -> _UsageTotals:
        budget = self._call_budget_required()
        reserved = _UsageTotals(
            budget.max_input_tokens,
            budget.max_output_tokens,
            budget.max_total_tokens,
            budget.max_cost_microusd,
        )
        actual = _UsageTotals(
            usage.input_tokens,
            usage.output_tokens,
            usage.total_tokens,
            usage.cost_upper_bound_microusd,
        )
        delta = reserved.component_max(actual).subtract(reserved)
        with self._usage_lock:
            current = self._assignment_usage[key]
            settled = current.add(delta)
            self._assignment_usage[key] = settled
            return settled

    def _usage_matches_provider(self, usage: object) -> bool:
        return (
            isinstance(usage, ModelProviderUsage)
            and usage.provider == self._provider_name
            and usage.model == self._model
            and usage.cost_rates == self._cost_rates
        )

    def _usage_exceeds_call_budget(self, usage: ModelProviderUsage) -> bool:
        budget = self._call_budget_required()
        return (
            usage.input_tokens > budget.max_input_tokens
            or usage.output_tokens > budget.max_output_tokens
            or usage.total_tokens > budget.max_total_tokens
            or usage.cost_upper_bound_microusd > budget.max_cost_microusd
        )

    def _emit_reserved_usage(
        self,
        assignment_id: str,
        submission_id: str,
        purpose: str,
        *,
        call_id: str,
        key: tuple[str, str],
        outcome: str,
    ) -> None:
        with self._usage_lock:
            totals = self._assignment_usage[key]
        self._emit_usage(
            self._usage_event(
                assignment_id,
                submission_id,
                purpose,
                call_id=call_id,
                outcome=outcome,
                usage=None,
                totals=totals,
            ),
            key=key,
        )

    def _usage_event(
        self,
        assignment_id: str,
        submission_id: str,
        purpose: str,
        *,
        call_id: str,
        outcome: str,
        usage: ModelProviderUsage | None,
        totals: _UsageTotals,
    ) -> ProviderUsageEvent:
        rates = self._cost_rates_required()
        call_budget = self._call_budget_required()
        assignment_budget = self._assignment_budget_required()
        accounted = _UsageTotals(
            call_budget.max_input_tokens,
            call_budget.max_output_tokens,
            call_budget.max_total_tokens,
            call_budget.max_cost_microusd,
        )
        if usage is not None:
            accounted = accounted.component_max(
                _UsageTotals(
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.total_tokens,
                    usage.cost_upper_bound_microusd,
                )
            )
        return ProviderUsageEvent(
            assignment_id=assignment_id,
            submission_id=submission_id,
            purpose=purpose,
            call_id=call_id,
            provider=self._provider_name_required(),
            model=self._model_required(),
            outcome=outcome,
            input_tokens=usage.input_tokens if usage is not None else None,
            output_tokens=usage.output_tokens if usage is not None else None,
            total_tokens=usage.total_tokens if usage is not None else None,
            cost_upper_bound_microusd=(
                usage.cost_upper_bound_microusd if usage is not None else None
            ),
            accounted_input_tokens=accounted.input_tokens,
            accounted_output_tokens=accounted.output_tokens,
            accounted_total_tokens=accounted.total_tokens,
            accounted_cost_microusd=accounted.cost_microusd,
            assignment_accounted_input_tokens=totals.input_tokens,
            assignment_accounted_output_tokens=totals.output_tokens,
            assignment_accounted_total_tokens=totals.total_tokens,
            assignment_accounted_cost_microusd=totals.cost_microusd,
            assignment_budget_input_tokens=assignment_budget.max_input_tokens,
            assignment_budget_output_tokens=assignment_budget.max_output_tokens,
            assignment_budget_total_tokens=assignment_budget.max_total_tokens,
            assignment_budget_cost_microusd=assignment_budget.max_cost_microusd,
            input_rate_microusd_per_million_tokens=(rates.input_microusd_per_million_tokens),
            output_rate_microusd_per_million_tokens=(rates.output_microusd_per_million_tokens),
            provider_response_id=(usage.provider_response_id if usage is not None else None),
            request_id=usage.request_id if usage is not None else None,
        )

    def _emit_usage(self, event: ProviderUsageEvent, *, key: tuple[str, str]) -> ProviderUsageEvent:
        sink = self._usage_event_sink
        if not callable(sink):
            raise WorkerRuntimeError("model_usage_record_failed", "model usage sink is unavailable")
        sink_failed = False
        recorded = event
        try:
            if isinstance(sink, FsyncJSONLUsageSink):
                recorded = sink.settle_call(event)
            else:
                sink(event)
        except Exception:
            sink_failed = True
        if sink_failed:
            self._exhaust_assignment_budget(key)
            raise WorkerRuntimeError(
                "model_usage_record_failed", "model usage could not be durably recorded"
            )
        with self._usage_lock:
            self._assignment_usage[key] = _event_assignment_totals(recorded)
        return recorded

    def _exhaust_assignment_budget(self, key: tuple[str, str]) -> None:
        budget = self._assignment_budget_required()
        with self._usage_lock:
            current = self._assignment_usage[key]
            self._assignment_usage[key] = _UsageTotals(
                max(current.input_tokens, budget.max_input_tokens),
                max(current.output_tokens, budget.max_output_tokens),
                max(current.total_tokens, budget.max_total_tokens),
                max(current.cost_microusd, budget.max_cost_microusd),
            )

    def _call_budget_required(self) -> ProviderUsageBudget:
        if not isinstance(self._call_budget, ProviderUsageBudget):
            raise WorkerRuntimeError(
                "model_provider_usage_invalid", "model usage configuration is invalid"
            )
        return self._call_budget

    def _assignment_budget_required(self) -> ProviderUsageBudget:
        if not isinstance(self._assignment_budget, ProviderUsageBudget):
            raise WorkerRuntimeError(
                "model_provider_usage_invalid", "model usage configuration is invalid"
            )
        return self._assignment_budget

    def _cost_rates_required(self) -> ProviderCostRates:
        if not isinstance(self._cost_rates, ProviderCostRates):
            raise WorkerRuntimeError(
                "model_provider_usage_invalid", "model usage configuration is invalid"
            )
        return self._cost_rates

    def _provider_name_required(self) -> str:
        if not isinstance(self._provider_name, str):
            raise WorkerRuntimeError(
                "model_provider_usage_invalid", "model usage configuration is invalid"
            )
        return self._provider_name

    def _model_required(self) -> str:
        if not isinstance(self._model, str):
            raise WorkerRuntimeError(
                "model_provider_usage_invalid", "model usage configuration is invalid"
            )
        return self._model


def _model_usage_binding(context: WorkerContext) -> tuple[str, str, str]:
    assignment_id = context.assignment.get("assignment_id")
    submission_id = context.assignment.get("submission_id")
    bundle_assignment = context.input_bundle.get("assignment")
    if submission_id is None and isinstance(bundle_assignment, Mapping):
        submission_id = bundle_assignment.get("submission_id")
    purpose = context.assignment.get("purpose")
    if (
        not isinstance(assignment_id, str)
        or not _USAGE_BINDING_ID.fullmatch(assignment_id)
        or not isinstance(submission_id, str)
        or not _USAGE_BINDING_ID.fullmatch(submission_id)
        or not isinstance(purpose, str)
        or not _SAFE_OPERATION.fullmatch(purpose)
    ):
        raise WorkerRuntimeError("adapter_input_invalid", "model usage binding is invalid")
    return assignment_id, submission_id, purpose


def _safe_usage_outcome(value: object) -> str:
    return value if isinstance(value, str) and value in _USAGE_OUTCOMES else "provider_failed"


def _decision_schema(
    assignment: Mapping[str, Any], input_bundle: Mapping[str, Any]
) -> Mapping[str, Any]:
    purpose = assignment.get("purpose")
    string = {"type": "string"}
    string_array = {"type": "array", "items": string}
    if purpose in _REVIEW_PURPOSES:
        finding = {
            "type": "object",
            "properties": {
                "finding_id": string,
                "summary": string,
                "blocking": {"type": "boolean"},
            },
            "required": ["finding_id", "summary", "blocking"],
            "additionalProperties": False,
        }
        properties: dict[str, Any] = {
                "type": {"type": "string", "enum": ["review"]},
                "verdict": {"type": "string", "enum": ["approve", "reject"]},
                "findings": {"type": "array", "items": finding},
                "checks": string_array,
                "evidence": string_array,
                "limitations": string_array,
                "escalation_reasons": {
                    "type": "array",
                    "uniqueItems": True,
                    "items": {"type": "string", "enum": sorted(ESCALATION_REASONS)},
                },
            }
        goal = input_bundle.get("goal_contract")
        if isinstance(goal, Mapping) and goal.get("value") is not None:
            exact_attestation = _strict_object_schema(
                {
                    "goal_sha256": {"const": goal.get("sha256")},
                    "reviewed_sha": {
                        "const": (
                            input_bundle.get("checkout", {}).get("head_sha")
                            if isinstance(input_bundle.get("checkout"), Mapping)
                            else None
                        )
                    },
                    "verdict": {"type": "string", "enum": ["PASS", "NEEDS_CHANGES"]},
                    "reviewer_system_policy_version": {
                        "const": REVIEWER_SYSTEM_POLICY_VERSION
                    },
                    "reviewer_system_policy_sha256": {
                        "const": REVIEWER_SYSTEM_POLICY_SHA256
                    },
                }
            )
            properties["goal_attestation"] = {"type": "object"}
            schema = _strict_object_schema(properties)
            schema["required"].remove("goal_attestation")
            schema["oneOf"] = [
                {
                    "properties": {"escalation_reasons": {"minItems": 1}},
                    "required": ["escalation_reasons"],
                },
                {
                    "properties": {
                        "escalation_reasons": {"maxItems": 0},
                        "goal_attestation": exact_attestation,
                    },
                    "required": ["escalation_reasons", "goal_attestation"],
                },
            ]
            return schema
        return _strict_object_schema(properties)
    if purpose == "adjudication":
        workflow = input_bundle.get("workflow")
        dispute = workflow.get("dispute") if isinstance(workflow, Mapping) else None
        finding_ids = dispute.get("finding_ids") if isinstance(dispute, Mapping) else None
        if (
            not isinstance(finding_ids, list)
            or not finding_ids
            or not all(isinstance(item, str) and item for item in finding_ids)
            or len(set(finding_ids)) != len(finding_ids)
        ):
            raise WorkerRuntimeError(
                "adapter_input_invalid", "adjudication input has no exact disputed findings"
            )
        decisions = _strict_object_schema(
            {
                finding_id: {"type": "string", "enum": ["sustain", "dismiss"]}
                for finding_id in finding_ids
            }
        )
        return _strict_object_schema(
            {
                "type": {"type": "string", "enum": ["adjudication"]},
                "decisions": decisions,
            }
        )
    if purpose == "integration":
        return _strict_object_schema(
            {
                "type": {"type": "string", "enum": ["integration"]},
                "approved": {"type": "boolean"},
            }
        )
    if purpose == "monitor":
        return _strict_object_schema(
            {
                "type": {"type": "string", "enum": ["monitor"]},
                "signal": {
                    "type": "string",
                    "enum": [
                        "healthy",
                        "required_ci_failure",
                        "protected_branch_integrity_failure",
                        "deployment_health_threshold",
                    ],
                },
            }
        )
    if purpose == "rollback":
        return _strict_object_schema(
            {
                "type": {"type": "string", "enum": ["rollback_proposal"]},
                "reason": string,
            }
        )
    raise WorkerRuntimeError(
        "adapter_input_invalid", "assignment purpose has no direct model decision schema"
    )


def _strict_object_schema(properties: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": dict(properties),
        "required": list(properties),
        "additionalProperties": False,
    }


def _validated_child_environment(environment: Mapping[str, str]) -> Mapping[str, str]:
    result: dict[str, str] = {}
    total_bytes = 0
    for name, value in environment.items():
        if not isinstance(name, str) or not _ENVIRONMENT_NAME.fullmatch(name):
            raise ValueError("child environment contains an invalid name")
        normalized = name.upper()
        if (
            normalized in _RESERVED_CHILD_ENVIRONMENT
            or normalized.startswith("DYLD_")
            or "ATTESTATION" in normalized
            or (
                "GOVERNANCE" in normalized
                and any(marker in normalized for marker in ("CREDENTIAL", "KEY", "SECRET", "TOKEN"))
            )
        ):
            raise ValueError("child environment attempts to override a protected variable")
        if not isinstance(value, str) or "\0" in value:
            raise ValueError("child environment contains an invalid value")
        total_bytes += len(name.encode()) + len(value.encode())
        if total_bytes > 65_536:
            raise ValueError("child environment exceeds its size bound")
        result[name] = value
    return result


def _environment_secret_values(environment: Mapping[str, str]) -> tuple[bytes, ...]:
    markers = ("API_KEY", "AUTH", "CREDENTIAL", "PASSWORD", "SECRET", "TOKEN")
    needles: set[bytes] = set()
    for name, value in environment.items():
        if not any(marker in name.upper() for marker in markers):
            continue
        if len(value.encode()) < 8:
            raise ValueError("child secret environment values must be at least 8 bytes")
        needles.add(value.encode())
        needles.add(json.dumps(value, ensure_ascii=True)[1:-1].encode())
        needles.add(json.dumps(value, ensure_ascii=False)[1:-1].encode())
    return tuple(needles)


def _json_copy(value: object) -> Any:
    if value is None:
        return None
    try:
        return json.loads(json.dumps(value, allow_nan=False, separators=(",", ":"), sort_keys=True))
    except (TypeError, ValueError):
        raise WorkerRuntimeError(
            "adapter_input_invalid", "worker context is not strict JSON"
        ) from None


def _reject_controller_secret_fields(value: object) -> None:
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key).lower().replace("-", "_")
            if key in _CONTROLLER_SECRET_FIELDS or key.endswith(
                ("_password", "_private_key", "_secret", "_token")
            ):
                raise WorkerRuntimeError(
                    "adapter_input_sensitive", "worker context contains protected material"
                )
            _reject_controller_secret_fields(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            _reject_controller_secret_fields(nested)


def _public_runner_result(value: object) -> Mapping[str, Any] | None:
    if value is None:
        return None
    if not is_dataclass(value):
        raise WorkerRuntimeError(
            "adapter_input_invalid", "isolated verification result is malformed"
        )
    raw = asdict(value)
    # Raw verification logs are not model input.  Their digest is the immutable
    # evidence passed between trust domains.
    raw.pop("output", None)
    return _json_copy(raw)


def _decode_decision(
    output: bytes,
    assignment: Mapping[str, Any],
    input_bundle: Mapping[str, Any] | None = None,
) -> WorkerDecision:
    try:
        value = json.loads(
            output.decode("utf-8"),
            parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
            object_pairs_hook=_unique_json_object,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise WorkerRuntimeError(
            "adapter_output_invalid", "worker process returned invalid JSON"
        ) from None
    if not isinstance(value, dict) or not isinstance(value.get("type"), str):
        raise WorkerRuntimeError(
            "adapter_decision_invalid", "worker process returned no typed decision"
        )
    decision_type = value["type"]
    purpose = assignment.get("purpose")
    expected_type = (
        "review"
        if purpose in _REVIEW_PURPOSES
        else {
            "adjudication": "adjudication",
            "integration": "integration",
            "monitor": "monitor",
            "rollback": "rollback_proposal",
        }.get(purpose)
    )
    if decision_type != expected_type:
        raise WorkerRuntimeError(
            "adapter_decision_mismatch", "typed decision does not match assignment purpose"
        )

    if decision_type == "review":
        _require_fields(
            value,
            required={"type", "verdict"},
            optional={
                "findings",
                "checks",
                "evidence",
                "limitations",
                "escalation_reasons",
                "goal_attestation",
            },
        )
        verdict = value["verdict"]
        findings = value.get("findings", [])
        if (
            verdict not in {"approve", "reject"}
            or not isinstance(findings, list)
            or not all(isinstance(finding, dict) for finding in findings)
        ):
            raise WorkerRuntimeError(
                "adapter_decision_invalid", "review decision fields are invalid"
            )
        checks = _string_tuple(value.get("checks", []))
        evidence = _string_tuple(value.get("evidence", []))
        limitations = _string_tuple(value.get("limitations", []))
        escalation_reasons = _string_tuple(value.get("escalation_reasons", []))
        if (
            len(set(escalation_reasons)) != len(escalation_reasons)
            or any(reason not in ESCALATION_REASONS for reason in escalation_reasons)
        ):
            raise WorkerRuntimeError(
                "adapter_decision_invalid", "review escalation reasons are invalid"
            )
        goal_attestation = value.get("goal_attestation")
        goal_mode = (
            isinstance(input_bundle, Mapping)
            and isinstance(input_bundle.get("goal_contract"), Mapping)
            and input_bundle["goal_contract"].get("value") is not None
        )
        if escalation_reasons:
            return ReviewDecision(
                verdict=verdict,
                findings=tuple(_json_copy(finding) for finding in findings),
                checks=checks,
                evidence=evidence,
                limitations=limitations,
                escalation_reasons=escalation_reasons,
                goal_attestation=None,
            )
        if goal_mode != isinstance(goal_attestation, Mapping):
            raise WorkerRuntimeError(
                "adapter_decision_invalid",
                "goal review output omitted or unexpectedly supplied an attestation",
            )
        if isinstance(goal_attestation, Mapping):
            _require_fields(
                goal_attestation,
                required={
                    "goal_sha256",
                    "reviewed_sha",
                    "verdict",
                    "reviewer_system_policy_version",
                    "reviewer_system_policy_sha256",
                },
            )
            if not all(isinstance(item, str) and item for item in goal_attestation.values()):
                raise WorkerRuntimeError(
                    "adapter_decision_invalid", "goal attestation fields are invalid"
                )
            expected_verdict = "PASS" if verdict == "approve" else "NEEDS_CHANGES"
            goal = input_bundle["goal_contract"]
            checkout = input_bundle.get("checkout")
            if (
                goal_attestation.get("goal_sha256") != goal.get("sha256")
                or not isinstance(checkout, Mapping)
                or goal_attestation.get("reviewed_sha") != checkout.get("head_sha")
                or goal_attestation.get("verdict") != expected_verdict
                or goal_attestation.get("reviewer_system_policy_version")
                != REVIEWER_SYSTEM_POLICY_VERSION
                or goal_attestation.get("reviewer_system_policy_sha256")
                != REVIEWER_SYSTEM_POLICY_SHA256
                or (
                    verdict == "approve"
                    and (value.get("limitations") or any(item.get("blocking") for item in findings))
                )
            ):
                raise WorkerRuntimeError(
                    "adapter_decision_invalid",
                    "goal attestation contradicts the exact review decision",
                )
        return ReviewDecision(
            verdict=verdict,
            findings=tuple(_json_copy(finding) for finding in findings),
            checks=checks,
            evidence=evidence,
            limitations=limitations,
            escalation_reasons=escalation_reasons,
            goal_attestation=(
                {str(key): str(item) for key, item in goal_attestation.items()}
                if isinstance(goal_attestation, Mapping)
                else None
            ),
        )

    if decision_type == "adjudication":
        _require_fields(value, required={"type", "decisions"})
        decisions = value["decisions"]
        if (
            not isinstance(decisions, dict)
            or not decisions
            or not all(
                isinstance(finding_id, str) and finding_id and decision in {"sustain", "dismiss"}
                for finding_id, decision in decisions.items()
            )
        ):
            raise WorkerRuntimeError(
                "adapter_decision_invalid", "adjudication decision fields are invalid"
            )
        return AdjudicationResult(decisions=_json_copy(decisions))

    if decision_type == "integration":
        _require_fields(value, required={"type", "approved"})
        if not isinstance(value["approved"], bool):
            raise WorkerRuntimeError(
                "adapter_decision_invalid", "integration decision fields are invalid"
            )
        return IntegrationDecision(approved=value["approved"])

    if decision_type == "monitor":
        _require_fields(value, required={"type", "signal"})
        if value["signal"] not in {
            "healthy",
            "required_ci_failure",
            "protected_branch_integrity_failure",
            "deployment_health_threshold",
        }:
            raise WorkerRuntimeError(
                "adapter_decision_invalid", "monitor decision fields are invalid"
            )
        return MonitorDecision(signal=value["signal"])

    if decision_type == "rollback_proposal":
        _require_fields(value, required={"type", "reason"})
        reason = value["reason"]
        if (
            not isinstance(reason, str)
            or not reason
            or reason != reason.strip()
            or not reason.isprintable()
            or len(reason) > 500
            or len(reason.encode("utf-8")) > 4096
        ):
            raise WorkerRuntimeError(
                "adapter_decision_invalid", "rollback decision fields are invalid"
            )
        return RollbackProposalDecision(reason=reason)

    raise WorkerRuntimeError(
        "adapter_decision_invalid", "worker process returned an unsupported decision"
    )


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _require_fields(
    value: Mapping[str, Any], *, required: set[str], optional: set[str] | None = None
) -> None:
    allowed = required | (optional or set())
    if not required <= set(value) or not set(value) <= allowed:
        raise WorkerRuntimeError(
            "adapter_decision_invalid", "typed worker decision fields are invalid"
        )


def _string_tuple(value: object) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or len(value) > 1_000
        or not all(isinstance(item, str) and len(item.encode()) <= 16_384 for item in value)
    ):
        raise WorkerRuntimeError(
            "adapter_decision_invalid", "typed worker decision strings are invalid"
        )
    return tuple(value)


class _Controller(Protocol):
    def run_once(self) -> WorkerRunResult: ...


@dataclass(frozen=True, slots=True)
class WorkerBinding:
    """One live controller/session pair created by the constitutional bootstrap."""

    controller: _Controller
    heartbeat_backend: CoordinationBackend
    session_id: str
    stop_session_on_shutdown: bool = True

    def __post_init__(self) -> None:
        if not self.session_id or self.session_id != self.session_id.strip():
            raise ValueError("worker binding requires a normalized session ID")


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    """Small allowlisted observability event; never carries exception text."""

    event: str
    level: str = "info"
    code: str | None = None
    consecutive_failures: int = 0
    operation: str | None = None

    def as_dict(self) -> Mapping[str, Any]:
        result: dict[str, Any] = {
            "event": self.event,
            "level": self.level,
            "consecutive_failures": self.consecutive_failures,
        }
        if self.code is not None:
            result["code"] = self.code
        if self.operation is not None:
            result["operation"] = self.operation
        return result


BindingFactory = Callable[[], WorkerBinding]
EventSink = Callable[[RuntimeEvent], None]
Waiter = Callable[[threading.Event, float], bool]


class WorkerDaemon:
    """Supervise one role worker without granting it any new authority."""

    def __init__(
        self,
        binding_factory: BindingFactory,
        *,
        poll_interval_seconds: float = 2,
        heartbeat_interval_seconds: float = 60,
        initial_backoff_seconds: float = 1,
        maximum_backoff_seconds: float = 60,
        backoff_multiplier: float = 2,
        event_sink: EventSink | None = None,
        clock: Callable[[], float] = time.monotonic,
        waiter: Waiter | None = None,
    ) -> None:
        if not 0 < poll_interval_seconds <= 300:
            raise ValueError("poll interval must be between 0 and 300 seconds")
        if not 0 < heartbeat_interval_seconds <= 240:
            raise ValueError("heartbeat interval must be between 0 and 240 seconds")
        if not 0 < initial_backoff_seconds <= maximum_backoff_seconds <= 900:
            raise ValueError("daemon backoff bounds are invalid")
        if not 1 < backoff_multiplier <= 10:
            raise ValueError("daemon backoff multiplier must be between 1 and 10")
        self._binding_factory = binding_factory
        self._poll_interval = poll_interval_seconds
        self._heartbeat_interval = heartbeat_interval_seconds
        self._initial_backoff = initial_backoff_seconds
        self._maximum_backoff = maximum_backoff_seconds
        self._backoff_multiplier = backoff_multiplier
        self._event_sink = event_sink or (lambda _event: None)
        self._clock = clock
        self._waiter = waiter or (lambda event, seconds: event.wait(seconds))
        self._stop = threading.Event()

    def stop(self) -> None:
        """Request a graceful stop; safe to call from a signal handler/thread."""

        self._stop.set()

    def run_delivery(self, delivery: Mapping[str, Any]) -> WorkerRunResult:
        """Run exactly one authenticated delivery without stopping its watcher session."""
        if self._stop.is_set():
            raise WorkerRuntimeError("delivery_cancelled", "delivery was cancelled")
        binding = self._binding_factory()
        if not isinstance(binding, WorkerBinding) or binding.stop_session_on_shutdown:
            raise WorkerRuntimeError("delivery_binding_invalid", "delivery requires an attached session")
        self._heartbeat(binding)
        if self._stop.is_set():
            raise WorkerRuntimeError("delivery_cancelled", "delivery was cancelled")
        result = binding.controller.run_once(delivery=delivery)
        if not isinstance(result, WorkerRunResult) or result.status != "completed":
            raise WorkerRuntimeError("delivery_work_pending", "delivery did not complete its work stage")
        return result

    def run(
        self,
        *,
        stop_event: threading.Event | None = None,
        max_cycles: int | None = None,
    ) -> None:
        if max_cycles is not None and max_cycles < 1:
            raise ValueError("max_cycles must be positive when provided")
        external_stop = stop_event or threading.Event()
        binding: WorkerBinding | None = None
        next_heartbeat = 0.0
        failures = 0
        cycles = 0
        self._emit(RuntimeEvent("daemon_started"))
        try:
            while not self._stopping(external_stop):
                if binding is None:
                    try:
                        candidate = self._binding_factory()
                        if not isinstance(candidate, WorkerBinding):
                            raise TypeError
                        self._heartbeat(candidate)
                    except Exception:
                        failures += 1
                        self._emit(
                            RuntimeEvent(
                                "binding_retry",
                                level="warning",
                                code="binding_unavailable",
                                consecutive_failures=failures,
                            )
                        )
                        self._pause_raw(self._backoff(failures), external_stop)
                        continue
                    binding = candidate
                    next_heartbeat = self._clock() + self._heartbeat_interval
                    self._emit(RuntimeEvent("binding_ready"))

                try:
                    if self._clock() >= next_heartbeat:
                        self._heartbeat(binding)
                        next_heartbeat = self._clock() + self._heartbeat_interval
                    result = binding.controller.run_once()
                    if not isinstance(result, WorkerRunResult) or result.status not in {
                        "idle",
                        "completed",
                    }:
                        raise WorkerRuntimeError(
                            "controller_result_invalid", "worker controller returned invalid state"
                        )
                    cycles += 1
                    failures = 0
                    operation = (
                        result.operation
                        if isinstance(result.operation, str)
                        and _SAFE_OPERATION.fullmatch(result.operation)
                        else None
                    )
                    self._emit(
                        RuntimeEvent(
                            "assignment_idle"
                            if result.status == "idle"
                            else "assignment_completed",
                            operation=operation,
                        )
                    )
                    delay = self._poll_interval
                except WorkerError as exc:
                    cycles += 1
                    code = _safe_code(exc.code)
                    failures += 1
                    if code in _FATAL_INTEGRITY_CODES:
                        self._emit(
                            RuntimeEvent(
                                "fatal_integrity_failure",
                                level="error",
                                code=code,
                                consecutive_failures=failures,
                            )
                        )
                        raise WorkerRuntimeError(
                            "daemon_integrity_failure", "worker daemon stopped on integrity failure"
                        ) from None
                    if code in _SESSION_ERROR_CODES:
                        self._emit(
                            RuntimeEvent(
                                "session_recovery",
                                level="warning",
                                code=code,
                                consecutive_failures=failures,
                            )
                        )
                        binding = None
                        next_heartbeat = 0
                    else:
                        self._emit(
                            RuntimeEvent(
                                "assignment_retry",
                                level="warning",
                                code=code,
                                consecutive_failures=failures,
                            )
                        )
                    delay = self._backoff(failures)
                except Exception:
                    cycles += 1
                    failures += 1
                    self._emit(
                        RuntimeEvent(
                            "runtime_retry",
                            level="error",
                            code="runtime_failure",
                            consecutive_failures=failures,
                        )
                    )
                    delay = self._backoff(failures)

                if max_cycles is not None and cycles >= max_cycles:
                    self.stop()
                    continue
                if binding is None:
                    self._pause_raw(delay, external_stop)
                    continue
                try:
                    next_heartbeat = self._pause_with_heartbeat(
                        delay, binding, next_heartbeat, external_stop
                    )
                except WorkerError as exc:
                    failures += 1
                    self._emit(
                        RuntimeEvent(
                            "session_recovery",
                            level="warning",
                            code=_safe_code(exc.code),
                            consecutive_failures=failures,
                        )
                    )
                    binding = None
                    next_heartbeat = 0
        finally:
            if binding is not None and binding.stop_session_on_shutdown:
                self._stop_session(binding)
            self._emit(RuntimeEvent("daemon_stopped"))

    def _heartbeat(self, binding: WorkerBinding) -> None:
        request_id = f"worker:idle-heartbeat:{uuid4()}"
        try:
            response = binding.heartbeat_backend.heartbeat(
                {
                    "session_id": binding.session_id,
                    "request_id": request_id,
                    "idempotency_key": request_id,
                }
            )
        except Exception:
            raise WorkerRuntimeError(
                "heartbeat_unavailable", "idle session heartbeat failed closed"
            ) from None
        if not isinstance(response, Mapping) or response.get("ok") is not True:
            error = response.get("error") if isinstance(response, Mapping) else None
            raw_code = error.get("code") if isinstance(error, Mapping) else None
            raise WorkerRuntimeError(_safe_code(raw_code), "idle session heartbeat failed closed")
        self._emit(RuntimeEvent("heartbeat_succeeded"))

    def _stop_session(self, binding: WorkerBinding) -> None:
        request_id = f"worker:stop-session:{uuid4()}"
        try:
            response = binding.heartbeat_backend.stop_session(
                {
                    "session_id": binding.session_id,
                    "request_id": request_id,
                    "idempotency_key": request_id,
                }
            )
            if not isinstance(response, Mapping) or response.get("ok") is not True:
                raise RuntimeError
        except Exception:
            self._emit(
                RuntimeEvent("session_stop_failed", level="warning", code="stop_unavailable")
            )
        else:
            self._emit(RuntimeEvent("session_stopped"))

    def _pause_with_heartbeat(
        self,
        seconds: float,
        binding: WorkerBinding,
        next_heartbeat: float,
        external_stop: threading.Event,
    ) -> float:
        deadline = self._clock() + seconds
        while not self._stopping(external_stop):
            now = self._clock()
            if now >= next_heartbeat:
                self._heartbeat(binding)
                next_heartbeat = self._clock() + self._heartbeat_interval
                continue
            remaining = deadline - now
            if remaining <= 0:
                break
            wait_for = min(remaining, next_heartbeat - now, 0.25)
            if self._waiter(self._stop, max(0, wait_for)):
                break
        return next_heartbeat

    def _pause_raw(self, seconds: float, external_stop: threading.Event) -> None:
        deadline = self._clock() + seconds
        while not self._stopping(external_stop):
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            if self._waiter(self._stop, min(remaining, 0.25)):
                break

    def _backoff(self, failures: int) -> float:
        return min(
            self._maximum_backoff,
            self._initial_backoff * (self._backoff_multiplier ** max(0, failures - 1)),
        )

    def _stopping(self, external_stop: threading.Event) -> bool:
        return self._stop.is_set() or external_stop.is_set()

    def _emit(self, event: RuntimeEvent) -> None:
        try:
            self._event_sink(event)
        except Exception:
            # Observability is deliberately fail-open and receives no authority.
            pass


def _safe_code(value: object) -> str:
    return (
        value
        if isinstance(value, str)
        and _EVENT_CODE.fullmatch(value)
        and value in _OBSERVABLE_ERROR_CODES
        else "worker_failure"
    )


__all__ = [
    "DirectModelJSONAdapter",
    "FsyncJSONLUsageSink",
    "FreshProcessJSONAdapter",
    "GitReviewMaterial",
    "ProviderUsageEvent",
    "ProviderUsageSink",
    "RuntimeEvent",
    "WorkerBinding",
    "WorkerDaemon",
    "WorkerRuntimeError",
]
