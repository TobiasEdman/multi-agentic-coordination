"""Production supervisor for the durable cross-runtime wakeup watcher.

This is the deployed counterpart of :class:`agentic_task.delivery.DurableRuntimeWatcher`.
It authenticates one receiver principal against the governance service, polls the
signed delivery outbox on a fixed cadence, executes a host-configured wake
command per delivery, and keeps a durable handled journal. The journal prevents
repeat wake calls after a durable receipt, including a lost ACK response. A wake
followed by a crash or journal failure can still repeat: the receiver must accept
and reconcile work by delivery ID before producing non-idempotent effects.

Every successful authenticated poll doubles as the participant's watcher-liveness
proof: the governance backend refuses autonomous merge authorization unless
each required principal has a valid session proof within its lease window. Running this
supervisor is therefore a hard deployment precondition for autonomy, not an
optional convenience.

The wake command is fail-closed: a non-zero exit leaves the delivery
unacknowledged so the service redelivers it.  The supervisor never interprets
delivery payloads; it only forwards the signed pointer-only record.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agentic_task.delivery import DeliveryError, DurableRuntimeWatcher
from agentic_task.governance_client import CredentialFileProvider
from agentic_task.remote import RemoteCoordinationBackend

PROJECT_ID_ENV = "AGENTIC_WATCHER_PROJECT_ID"
JOURNAL_ROOT_ENV = "AGENTIC_WATCHER_JOURNAL_ROOT"
WAKE_COMMAND_ENV = "AGENTIC_WATCHER_WAKE_COMMAND_JSON"
POLL_SECONDS_ENV = "AGENTIC_WATCHER_POLL_SECONDS"
WAKE_TIMEOUT_ENV = "AGENTIC_WATCHER_WAKE_TIMEOUT_SECONDS"
CLONE_ID_ENV = "AGENTIC_WATCHER_CLONE_ID"
WORKTREE_ID_ENV = "AGENTIC_WATCHER_WORKTREE_ID"
ROLE_ENV = "AGENTIC_WATCHER_ROLE"
RUNTIME_ENV = "AGENTIC_WATCHER_RUNTIME"
MODEL_ENV = "AGENTIC_WATCHER_MODEL"
GOVERNANCE_URL_ENV = "AGENTIC_GOVERNANCE_URL"
GOVERNANCE_TOKEN_FILE_ENV = "AGENTIC_GOVERNANCE_TOKEN_FILE"

# The service-side default watcher lease is 900 seconds.  The poll cadence
# must keep several polls inside one lease so a single transient failure does
# not silently disable autonomy.
MIN_POLL_SECONDS = 5
MAX_POLL_SECONDS = 300
DEFAULT_POLL_SECONDS = 60
DEFAULT_WAKE_TIMEOUT_SECONDS = 120
ALLOWED_RUNTIMES = frozenset({"claude", "codex"})


class WatcherConfigurationError(RuntimeError):
    """Redacted, fail-closed watcher startup error."""


class WatcherWakeError(RuntimeError):
    """A wake command failed; the delivery must stay unacknowledged."""


def _required_string(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name)
    if not isinstance(value, str) or not value or value != value.strip():
        raise WatcherConfigurationError(f"{name} must be an explicit normalized value")
    return value


def _bounded_int(
    environment: Mapping[str, str],
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = environment.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise WatcherConfigurationError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise WatcherConfigurationError(
            f"{name} must be between {minimum} and {maximum} seconds"
        )
    return value


def _wake_command(environment: Mapping[str, str]) -> tuple[str, ...]:
    raw = _required_string(environment, WAKE_COMMAND_ENV)
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise WatcherConfigurationError(
            f"{WAKE_COMMAND_ENV} must be a JSON argv array"
        ) from exc
    if (
        not isinstance(decoded, list)
        or not decoded
        or any(not isinstance(item, str) or not item for item in decoded)
    ):
        raise WatcherConfigurationError(f"{WAKE_COMMAND_ENV} must be a JSON argv array")
    executable = Path(decoded[0])
    if not executable.is_absolute():
        raise WatcherConfigurationError("wake command executable must be an absolute path")
    return tuple(decoded)


def command_wake_handler(
    argv: Sequence[str],
    *,
    timeout_seconds: int,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> Callable[[Mapping[str, Any]], None]:
    """Forward one signed delivery record to the host wake command, fail-closed."""

    frozen = tuple(argv)

    def wake(delivery: Mapping[str, Any]) -> None:
        encoded = json.dumps(
            delivery, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        try:
            completed = runner(
                list(frozen),
                input=encoded,
                timeout=timeout_seconds,
                capture_output=True,
                shell=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WatcherWakeError("wake command did not complete") from exc
        if completed.returncode != 0:
            raise WatcherWakeError(
                f"wake command exited with status {completed.returncode}"
            )

    return wake


def _session_bootstrap(
    backend: RemoteCoordinationBackend,
    environment: Mapping[str, str],
) -> None:
    """Start one authenticated receiver session; the service binds identity."""

    role = _required_string(environment, ROLE_ENV)
    runtime = _required_string(environment, RUNTIME_ENV)
    if runtime not in ALLOWED_RUNTIMES:
        raise WatcherConfigurationError(f"{RUNTIME_ENV} must be one of claude or codex")
    request_id = f"watcher-session-{os.getpid()}-{int(time.time())}"
    response = backend.start_session(
        {
            "request_id": request_id,
            "idempotency_key": request_id,
            "clone_id": _required_string(environment, CLONE_ID_ENV),
            "worktree_id": _required_string(environment, WORKTREE_ID_ENV),
            "roles": [role],
            "runtime": runtime,
            "model": _required_string(environment, MODEL_ENV),
        }
    )
    if not isinstance(response, Mapping) or response.get("ok") is not True:
        raise WatcherConfigurationError("watcher session could not be started")


def build_watcher(
    environment: Mapping[str, str],
    *,
    backend: RemoteCoordinationBackend | None = None,
) -> tuple[DurableRuntimeWatcher, int]:
    """Construct the authenticated watcher and its poll cadence."""

    project_id = _required_string(environment, PROJECT_ID_ENV)
    journal_root = Path(_required_string(environment, JOURNAL_ROOT_ENV))
    poll_seconds = _bounded_int(
        environment,
        POLL_SECONDS_ENV,
        default=DEFAULT_POLL_SECONDS,
        minimum=MIN_POLL_SECONDS,
        maximum=MAX_POLL_SECONDS,
    )
    wake_timeout = _bounded_int(
        environment,
        WAKE_TIMEOUT_ENV,
        default=DEFAULT_WAKE_TIMEOUT_SECONDS,
        minimum=1,
        maximum=3600,
    )
    wake = command_wake_handler(_wake_command(environment), timeout_seconds=wake_timeout)
    if backend is None:
        governance_url = _required_string(environment, GOVERNANCE_URL_ENV)
        token_path = Path(_required_string(environment, GOVERNANCE_TOKEN_FILE_ENV))
        backend = RemoteCoordinationBackend(
            governance_url,
            CredentialFileProvider(token_path, environment=environment).get_credential,
        )
    _session_bootstrap(backend, environment)
    watcher = DurableRuntimeWatcher(
        backend,
        project_id=project_id,
        journal_root=journal_root,
        wake=wake,
        safety_critical=True,
    )
    return watcher, poll_seconds


def _emit(event: str, detail: Mapping[str, Any] | None = None) -> None:
    record: dict[str, Any] = {"event": event, "ts": int(time.time())}
    if detail:
        record.update(detail)
    print(json.dumps(record, sort_keys=True), flush=True)


def run_supervisor(
    environment: Mapping[str, str],
    *,
    backend: RemoteCoordinationBackend | None = None,
    sleep: Callable[[float], None] = time.sleep,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Poll until stopped.  Failures back off but never fake acknowledgement."""

    watcher, poll_seconds = build_watcher(environment, backend=backend)
    stopping = should_stop or (lambda: False)
    consecutive_failures = 0
    _emit("watcher.started", {"poll_seconds": poll_seconds})
    while not stopping():
        try:
            acknowledged = watcher.poll_once()
            consecutive_failures = 0
            if acknowledged:
                _emit("watcher.acknowledged", {"count": acknowledged})
        except (DeliveryError, WatcherWakeError, OSError) as exc:
            consecutive_failures += 1
            _emit(
                "watcher.poll_failed",
                {"failures": consecutive_failures, "error": type(exc).__name__},
            )
            print(f"watcher poll failed: {exc}", file=sys.stderr, flush=True)
            if consecutive_failures >= 10:
                # Persistent failure: exit non-zero so the service manager
                # restarts with a fresh session instead of silently idling
                # while the service-side lease expires.
                _emit("watcher.giving_up", {"failures": consecutive_failures})
                return 1
        backoff = min(poll_seconds * (2 ** min(consecutive_failures, 3)), 300)
        sleep(backoff if consecutive_failures else poll_seconds)
    _emit("watcher.stopped")
    return 0


def main() -> int:
    stop_requested = False

    def request_stop(_signal: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        return run_supervisor(os.environ, should_stop=lambda: stop_requested)
    except (WatcherConfigurationError, DeliveryError, ValueError, OSError) as exc:
        print(f"pilot watcher startup failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
