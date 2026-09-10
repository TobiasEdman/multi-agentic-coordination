"""Production supervisor for the durable cross-runtime wakeup watcher.

This is the deployed counterpart of :class:`agentic_task.delivery.DurableRuntimeWatcher`.
It authenticates one receiver runtime against the governance service, polls the
signed delivery outbox on a fixed cadence, executes a host-configured wake
command per delivery, and keeps the durable handled journal that makes wakeups
at-least-once without double invocation.

Every successful authenticated poll doubles as the runtime's watcher-liveness
proof: the governance backend refuses autonomous merge authorization unless
each required runtime has polled within its lease window.  Running this
supervisor is therefore a hard deployment precondition for autonomy, not an
optional convenience.

An authenticated poll does *not* renew the session lease -- only ``heartbeat``
does -- so the supervisor renews on its own cadence in a background thread.
That thread keeps the session alive across both idle periods and wake commands
that run longer than one lease.  If renewal fails, or the service reports the
session expired, the supervisor exits non-zero so the service manager restarts
it with a fresh session rather than idling against a dead lease.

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
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentic_task.delivery import DeliveryError, DurableRuntimeWatcher
from agentic_task.governance_client import CredentialFileProvider
from agentic_task.remote import (
    RemoteAPIError,
    RemoteCoordinationBackend,
    RemoteCoordinationError,
)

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
HEARTBEAT_SECONDS_ENV = "AGENTIC_WATCHER_HEARTBEAT_SECONDS"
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

# The service-side default *session* TTL is 300 seconds and is renewed only by
# heartbeat.  The default below keeps two renewals inside one TTL so a single
# transient heartbeat failure does not expire the session.  Renewal runs in its
# own thread, so it is independent of both the poll cadence and the wake
# timeout, which may legitimately exceed one TTL.
MIN_HEARTBEAT_SECONDS = 5
MAX_HEARTBEAT_SECONDS = 1800
DEFAULT_HEARTBEAT_SECONDS = 120
# Consecutive heartbeat failures tolerated before the supervisor stops trusting
# its session and exits for a clean restart.
MAX_HEARTBEAT_FAILURES = 3
SESSION_EXPIRED_CODE = "session_expired"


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


@dataclass(frozen=True)
class _SessionBinding:
    """The identifiers a heartbeat must present to renew this session."""

    session_id: str
    credential_id: str


def _binding_from_response(response: Mapping[str, Any]) -> _SessionBinding:
    """Read the session binding the service assigned, fail-closed.

    The service binds identity, so it -- not this process -- decides
    ``session_id`` and ``credential_id``.  They are returned nested under
    ``session`` by the coordination backend; accept a flat response too rather
    than depend on one envelope shape.  A response that carries neither is a
    hard error: without both fields the supervisor could never renew, and
    silently degrading to "no renewal" is the defect this indirection exists to
    prevent.
    """

    nested = response.get("session")
    source: Mapping[str, Any] = nested if isinstance(nested, Mapping) else response
    session_id = source.get("session_id")
    credential_id = source.get("credential_id")
    if (
        not isinstance(session_id, str)
        or not session_id
        or not isinstance(credential_id, str)
        or not credential_id
    ):
        raise WatcherConfigurationError(
            "watcher session response did not bind a renewable session"
        )
    return _SessionBinding(session_id=session_id, credential_id=credential_id)


def _session_bootstrap(
    backend: RemoteCoordinationBackend,
    environment: Mapping[str, str],
) -> _SessionBinding:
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
    return _binding_from_response(response)


class SessionRenewal:
    """Renew the watcher session on its own cadence, independent of polling.

    Polling does not extend the session lease, and a wake command may run
    longer than one lease, so renewal cannot be driven from the poll loop.  This
    runs a daemon thread that calls the service's existing ``heartbeat``
    operation until stopped.  It never fabricates success: the first expiry and
    the ``MAX_HEARTBEAT_FAILURES``-th consecutive failure are both recorded for
    the supervisor to act on.
    """

    def __init__(
        self,
        backend: RemoteCoordinationBackend,
        binding: _SessionBinding,
        *,
        project_id: str,
        interval_seconds: int,
        emit: Callable[[str, Mapping[str, Any] | None], None],
    ) -> None:
        self._backend = backend
        self._binding = binding
        self._project_id = project_id
        self._interval = interval_seconds
        self._emit = emit
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._failure: BaseException | None = None
        self._expired = False
        self.renewals = 0

    @property
    def failure(self) -> BaseException | None:
        with self._lock:
            return self._failure

    @property
    def expired(self) -> bool:
        with self._lock:
            return self._expired

    def start(self) -> None:
        thread = threading.Thread(
            target=self._run, name="agentic-watcher-heartbeat", daemon=True
        )
        self._thread = thread
        thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=self._interval + 5)

    def heartbeat_once(self) -> None:
        """One renewal attempt.  Raises on a refusal the caller must see."""

        request_id = f"watcher-heartbeat-{os.getpid()}-{int(time.time())}"
        response = self._backend.heartbeat(
            {
                "request_id": request_id,
                "project_id": self._project_id,
                "session_id": self._binding.session_id,
                "credential_id": self._binding.credential_id,
            }
        )
        if not isinstance(response, Mapping) or response.get("ok") is not True:
            raise RemoteCoordinationError("session heartbeat was refused")
        with self._lock:
            self.renewals += 1

    def _run(self) -> None:
        consecutive = 0
        while not self._stop.wait(self._interval):
            try:
                self.heartbeat_once()
            except RemoteAPIError as exc:
                if getattr(exc, "code", None) == SESSION_EXPIRED_CODE:
                    with self._lock:
                        self._expired = True
                        self._failure = exc
                    self._emit("watcher.session_expired", {"stage": "heartbeat"})
                    return
                consecutive += 1
                self._record_failure(exc, consecutive)
            except (RemoteCoordinationError, OSError) as exc:
                consecutive += 1
                self._record_failure(exc, consecutive)
            else:
                consecutive = 0
        return

    def _record_failure(self, exc: BaseException, consecutive: int) -> None:
        self._emit(
            "watcher.heartbeat_failed",
            {"failures": consecutive, "error": type(exc).__name__},
        )
        if consecutive >= MAX_HEARTBEAT_FAILURES:
            with self._lock:
                self._failure = exc
            self._stop.set()


@dataclass(frozen=True)
class WatcherRuntime:
    """One authenticated watcher plus the cadences that keep it alive."""

    watcher: DurableRuntimeWatcher
    poll_seconds: int
    renewal: SessionRenewal


def build_watcher(
    environment: Mapping[str, str],
    *,
    backend: RemoteCoordinationBackend | None = None,
) -> WatcherRuntime:
    """Construct the authenticated watcher, its poll cadence and its renewal."""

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
    heartbeat_seconds = _bounded_int(
        environment,
        HEARTBEAT_SECONDS_ENV,
        default=DEFAULT_HEARTBEAT_SECONDS,
        minimum=MIN_HEARTBEAT_SECONDS,
        maximum=MAX_HEARTBEAT_SECONDS,
    )
    wake = command_wake_handler(_wake_command(environment), timeout_seconds=wake_timeout)
    if backend is None:
        governance_url = _required_string(environment, GOVERNANCE_URL_ENV)
        token_path = Path(_required_string(environment, GOVERNANCE_TOKEN_FILE_ENV))
        backend = RemoteCoordinationBackend(
            governance_url,
            CredentialFileProvider(token_path, environment=environment).get_credential,
        )
    binding = _session_bootstrap(backend, environment)
    watcher = DurableRuntimeWatcher(
        backend,
        project_id=project_id,
        journal_root=journal_root,
        wake=wake,
        safety_critical=True,
    )
    renewal = SessionRenewal(
        backend,
        binding,
        project_id=project_id,
        interval_seconds=heartbeat_seconds,
        emit=_emit,
    )
    return WatcherRuntime(watcher=watcher, poll_seconds=poll_seconds, renewal=renewal)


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

    runtime = build_watcher(environment, backend=backend)
    watcher = runtime.watcher
    poll_seconds = runtime.poll_seconds
    renewal = runtime.renewal
    stopping = should_stop or (lambda: False)
    consecutive_failures = 0
    renewal.start()
    _emit("watcher.started", {"poll_seconds": poll_seconds})
    try:
        while not stopping():
            # A dead session cannot be recovered in-process: identity is bound
            # once at bootstrap.  Exit for a clean restart rather than burn the
            # backoff ladder against a lease that will never come back.
            if renewal.expired:
                _emit("watcher.giving_up", {"reason": "session_expired"})
                return 1
            renewal_failure = renewal.failure
            if renewal_failure is not None:
                _emit(
                    "watcher.giving_up",
                    {
                        "reason": "heartbeat_failed",
                        "error": type(renewal_failure).__name__,
                    },
                )
                return 1
            try:
                acknowledged = watcher.poll_once()
                consecutive_failures = 0
                if acknowledged:
                    _emit("watcher.acknowledged", {"count": acknowledged})
            except RemoteAPIError as exc:
                if getattr(exc, "code", None) == SESSION_EXPIRED_CODE:
                    # Managed exit with a structured event.  Previously this
                    # propagated as an unhandled traceback, so the event stream
                    # recorded nothing at all for the most likely failure.
                    _emit("watcher.session_expired", {"stage": "poll"})
                    print("watcher session expired", file=sys.stderr, flush=True)
                    return 1
                consecutive_failures += 1
                if _report_poll_failure(exc, consecutive_failures):
                    return 1
            except (
                DeliveryError,
                WatcherWakeError,
                RemoteCoordinationError,
                OSError,
            ) as exc:
                consecutive_failures += 1
                if _report_poll_failure(exc, consecutive_failures):
                    return 1
            backoff = min(poll_seconds * (2 ** min(consecutive_failures, 3)), 300)
            sleep(backoff if consecutive_failures else poll_seconds)
    finally:
        renewal.stop()
    _emit("watcher.stopped")
    return 0


def _report_poll_failure(exc: BaseException, consecutive_failures: int) -> bool:
    """Record one poll failure; return True when the supervisor should exit."""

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
        return True
    return False


def main() -> int:
    stop_requested = False

    def request_stop(_signal: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        return run_supervisor(os.environ, should_stop=lambda: stop_requested)
    except (
        WatcherConfigurationError,
        DeliveryError,
        RemoteCoordinationError,
        ValueError,
        OSError,
    ) as exc:
        # RemoteCoordinationError is listed explicitly: a refusal from the
        # service is an expected operating condition, not a crash, and must
        # exit with a redacted message instead of a traceback.
        print(f"pilot watcher startup failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
