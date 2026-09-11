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
import tempfile
import threading
import time
import uuid
from time import monotonic
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentic_task.delivery import DeliveryError, DurableRuntimeWatcher
from agentic_task.governance_client import CredentialFileProvider
from agentic_task.remote import RemoteAPIError, RemoteCoordinationBackend, RemoteCoordinationError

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
MAX_HEARTBEAT_SECONDS = 60.0
# Smaller effective leases cannot support a useful renewal/backoff cadence.
MIN_EFFECTIVE_LEASE_SECONDS = 0.3
ALLOWED_RUNTIMES = frozenset({"claude", "codex"})


class WatcherConfigurationError(RuntimeError):
    """Redacted, fail-closed watcher startup error."""


class WatcherWakeError(RuntimeError):
    """A wake command failed; the delivery must stay unacknowledged."""


class WatcherSessionError(RuntimeError):
    """A redacted session error from a malformed or unsuccessful response."""

    def __init__(self, code: str = "session_lease_invalid") -> None:
        super().__init__("watcher session could not be renewed")
        self.code = code


def _successful_response(response: Any) -> Mapping[str, Any]:
    if not isinstance(response, Mapping):
        raise WatcherSessionError()
    if response.get("ok") is not True:
        error = response.get("error", {})
        code = error.get("code") if isinstance(error, Mapping) else None
        raise WatcherSessionError(code if isinstance(code, str) else "session_lease_invalid")
    return response


class _SessionLease:
    def __init__(self, backend: RemoteCoordinationBackend, environment: Mapping[str, str]) -> None:
        self.backend = backend
        self.binding = {
            "project_id": _required_string(environment, PROJECT_ID_ENV),
            "clone_id": _required_string(environment, CLONE_ID_ENV),
            "worktree_id": _required_string(environment, WORKTREE_ID_ENV),
            "roles": [_required_string(environment, ROLE_ENV)],
            "runtime": _required_string(environment, RUNTIME_ENV),
            "model": _required_string(environment, MODEL_ENV),
        }
        if self.binding["runtime"] not in ALLOWED_RUNTIMES:
            raise WatcherConfigurationError(f"{RUNTIME_ENV} must be one of claude or codex")
        self.interval = MAX_HEARTBEAT_SECONDS
        self._next_renewal: float | None = None
        self._identity: dict[str, str] | None = None
        self._principal_identity: dict[str, str] | None = None

    def _request(self) -> dict[str, Any]:
        request_id = "watcher-session-" + uuid.uuid4().hex
        return self.bound_request({
            **self.binding, "request_id": request_id, "idempotency_key": request_id,
        })

    def bound_request(self, request: Mapping[str, Any]) -> dict[str, Any]:
        identity = {"project_id": self.binding["project_id"]}
        if self._identity is not None:
            identity.update({key: value for key, value in self._identity.items() if key not in {"device_id", "started_at"}})
        if any(key in request and request[key] != value for key, value in identity.items()):
            raise WatcherSessionError("session_binding_mismatch")
        return {**request, **identity}

    def _accept_response(
        self, response: Mapping[str, Any], *, request_id: str, heartbeat: bool,
        request_started: float,
    ) -> None:
        session = response.get("session_binding" if heartbeat else "session")
        if not isinstance(session, Mapping):
            raise WatcherSessionError("session_binding_required")
        if heartbeat and (
            session.get("schema_version") != "1"
            or session.get("request_id") != request_id
            or any(session.get(field) != response.get(field) for field in (
                "session_id", "expires_at", "server_time",
            ))
        ):
            raise WatcherSessionError("session_binding_mismatch")
        if session.get("status") != "active":
            raise WatcherSessionError("session_binding_mismatch")
        if any(session.get(field) != value for field, value in self.binding.items()):
            raise WatcherSessionError("session_binding_mismatch")
        identity = {field: session.get(field) for field in (
            "session_id", "credential_id", "agent_principal_id", "human_principal_id",
            "delegation_root_id", "device_id", "started_at",
        )}
        if any(not isinstance(value, str) or not value or value != value.strip()
               for value in identity.values()):
            raise WatcherSessionError("session_binding_mismatch")
        if self._identity is not None and identity != self._identity:
            raise WatcherSessionError("session_binding_mismatch")
        try:
            started = datetime.fromisoformat(identity["started_at"].replace("Z", "+00:00"))
            if started.tzinfo is None:
                raise ValueError("timezone required")
        except (ValueError, OverflowError) as exc:
            raise WatcherSessionError("session_binding_mismatch") from exc
        principal = {key: value for key, value in identity.items()
                     if key not in {"session_id", "credential_id", "started_at"}}
        if self._principal_identity is not None and principal != self._principal_identity:
            raise WatcherSessionError("session_binding_mismatch")
        self._read_lease(response, request_started=request_started)
        self._identity = identity
        self._principal_identity = principal

    def _read_lease(
        self, response: Mapping[str, Any], *, request_started: float | None = None,
    ) -> None:
        session = response.get("session", response)
        try:
            if not isinstance(session, Mapping):
                raise ValueError("session must be an object")
            expires = datetime.fromisoformat(session["expires_at"].replace("Z", "+00:00"))
            server_time = datetime.fromisoformat(response["server_time"].replace("Z", "+00:00"))
            if expires.tzinfo is None or server_time.tzinfo is None:
                raise ValueError("timezone required")
            remaining = (
                expires.astimezone(timezone.utc) - server_time.astimezone(timezone.utc)
            ).total_seconds()
            if remaining <= 0:
                raise ValueError("session already expired")
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            raise WatcherSessionError() from exc
        received = monotonic()
        # The server's remaining TTL was measured before its response arrived.
        # Charge the full round trip conservatively, without comparing host clocks.
        elapsed = 0.0 if request_started is None else max(0.0, received - request_started)
        effective_remaining = remaining - elapsed
        if effective_remaining < MIN_EFFECTIVE_LEASE_SECONDS:
            raise WatcherSessionError("session_lease_too_short")
        interval = min(MAX_HEARTBEAT_SECONDS, effective_remaining / 3)
        self.interval = interval
        self._next_renewal = received + interval

    def bootstrap(self) -> None:
        # Rebootstrap may adopt operator-rotated session material for this
        # principal, but never silently switch people, agents or devices.
        self._identity = None
        self._next_renewal = None
        request = self._request()
        started = monotonic()
        try:
            response = _successful_response(self.backend.start_session(request))
        except (RemoteAPIError, WatcherSessionError) as exc:
            if exc.code != "session_id_conflict":
                raise
            self.renew()
            return
        self._accept_response(
            response, request_id=request["request_id"], heartbeat=False, request_started=started,
        )

    def renew(self) -> None:
        """Force a fresh strict check, including immediately before every wake."""
        # A known failed check must not leave a seemingly healthy cached schedule.
        self._next_renewal = None
        request = {**self._request(), "require_session_binding": True}
        started = monotonic()
        self._accept_response(
            _successful_response(self.backend.heartbeat(request)),
            request_id=request["request_id"], heartbeat=True, request_started=started,
        )

    def seconds_until_renewal(self) -> float:
        if self._next_renewal is None:
            return 0.0
        return max(0.0, self._next_renewal - monotonic())

    def renew_if_due(self) -> None:
        if self.seconds_until_renewal() <= 0:
            self.renew()

    def idle(
        self,
        seconds: float,
        sleep: Callable[[float], None],
        stopping: Callable[[], bool],
    ) -> None:
        remaining = seconds
        while remaining > 0 and not stopping():
            self.renew_if_due()
            step = min(remaining, self.seconds_until_renewal())
            if step <= 0:
                continue
            sleep(step)
            remaining -= step
            if not stopping():
                self.renew_if_due()


class _RenewingDeliveryClient:
    def __init__(self, lease: _SessionLease, *, assignment_delivery: bool = False) -> None:
        self.lease = lease
        self.assignment_delivery = assignment_delivery

    def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.lease.renew_if_due()
        if self.assignment_delivery:
            request = {**request, "assignment_delivery": True, "recover_previous_sessions": True}
        return self.lease.backend.read_deliveries(self.lease.bound_request(request))

    def acknowledge_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.lease.renew_if_due()
        return self.lease.backend.acknowledge_delivery(self.lease.bound_request(request))


@dataclass(frozen=True)
class _WatcherRuntime:
    watcher: DurableRuntimeWatcher
    poll_seconds: int
    lease: _SessionLease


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
        raise WatcherConfigurationError(f"{name} must be between {minimum} and {maximum} seconds")
    return value


def _wake_command(environment: Mapping[str, str]) -> tuple[str, ...]:
    raw = _required_string(environment, WAKE_COMMAND_ENV)
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise WatcherConfigurationError(f"{WAKE_COMMAND_ENV} must be a JSON argv array") from exc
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
    heartbeat: Callable[[], None] | None = None,
    heartbeat_interval: Callable[[], float] = lambda: MAX_HEARTBEAT_SECONDS,
    heartbeat_due_in: Callable[[], float] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Callable[[Mapping[str, Any]], None]:
    """Forward one signed delivery record to the host wake command, fail-closed."""

    frozen = tuple(argv)

    def wake(delivery: Mapping[str, Any]) -> None:
        encoded = json.dumps(
            delivery, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        try:
            if heartbeat is None:
                completed = runner(
                    list(frozen),
                    input=encoded,
                    timeout=timeout_seconds,
                    capture_output=True,
                    shell=False,
                )
            else:
                completed = _run_renewed_command(
                    frozen,
                    encoded,
                    timeout_seconds,
                    heartbeat,
                    heartbeat_interval,
                    should_stop,
                    heartbeat_due_in,
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WatcherWakeError("wake command did not complete") from exc
        if completed.returncode != 0:
            raise WatcherWakeError(f"wake command exited with status {completed.returncode}")

    return wake


def _cleanup_attempt(stage: str, action: Callable[[], Any]) -> bool:
    """Secondary cleanup/reporting failures must never replace a primary error."""
    try:
        action()
        return True
    except BaseException as exc:
        try:
            _emit("watcher.wake_cleanup_failed", {"stage": stage, "error": type(exc).__name__})
        except BaseException:
            pass
        return False


@contextmanager
def _wake_input_file():
    source = tempfile.TemporaryFile()
    stream = source.__enter__()
    try:
        yield stream
    except BaseException:
        failure = sys.exc_info()
        _cleanup_attempt("input_close", lambda: source.__exit__(*failure))
        raise
    else:
        try:
            source.__exit__(None, None, None)
        except Exception as exc:
            raise WatcherWakeError("wake input cleanup failed") from exc


def _run_renewed_command(
    argv: Sequence[str],
    encoded: bytes,
    timeout: float,
    heartbeat: Callable[[], None],
    interval: Callable[[], float],
    should_stop: Callable[[], bool] | None,
    heartbeat_due_in: Callable[[], float] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Renew the session with an independent deadline/cancellation watchdog.

    Renewal I/O may block until its transport timeout. The watchdog still kills
    the wake process group promptly; the caller waits for that I/O to unwind.
    """

    def stop_requested() -> bool:
        try:
            return should_stop is not None and should_stop()
        except (WatcherSessionError, RemoteCoordinationError, WatcherWakeError):
            raise
        except Exception as exc:
            raise WatcherWakeError("wake stop check failed") from exc

    if stop_requested():
        raise WatcherWakeError("wake command cancelled")
    heartbeat()
    deadline = monotonic() + timeout
    next_heartbeat = monotonic() + interval() if heartbeat_due_in is None else None

    def renewal_due_in() -> float:
        if heartbeat_due_in is not None:
            return heartbeat_due_in()
        assert next_heartbeat is not None
        return max(0.0, next_heartbeat - monotonic())
    # Python 3.11/3.12 do not resume a partial stdin write when communicate()
    # is retried without input after a timeout. Give the child a complete
    # anonymous file at offset zero instead. Keep it open through supervised
    # cleanup; renewal/cancellation waits then only drain output pipes.
    # Allocate synchronization before spawning: allocation failure owns no child.
    monitor_done = threading.Event()
    kill_lock = threading.Lock()
    interruptions: list[BaseException] = []
    monitor: threading.Thread | None = None
    monitor_finished = False
    primary_failure: BaseException | None = None
    with _wake_input_file() as delivery_input:
        delivery_input.write(encoded)
        delivery_input.seek(0)
        process = subprocess.Popen(
            list(argv),
            stdin=delivery_input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=True,
        )
        group_killed = False

        def kill_group() -> None:
            nonlocal group_killed
            with kill_lock:
                if group_killed:
                    return
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                group_killed = True

        def signal_for_cleanup() -> None:
            if not _cleanup_attempt("signal_group", kill_group):
                _cleanup_attempt("signal_process", process.kill)

        def enforce_limits() -> None:
            try:
                while not monitor_done.is_set():
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    if stop_requested():
                        raise WatcherWakeError("wake command cancelled")
                    monitor_done.wait(min(0.05, remaining))
            except BaseException as exc:
                failure = exc
                if isinstance(exc, Exception) and not isinstance(exc, (
                    WatcherWakeError, WatcherSessionError, RemoteCoordinationError,
                    subprocess.TimeoutExpired,
                )):
                    failure = WatcherWakeError("wake watchdog failed")
                    failure.__cause__ = exc
                interruptions.append(failure)
                signal_for_cleanup()

        def finish_monitor() -> None:
            nonlocal monitor_finished
            if monitor_finished:
                return
            monitor_done.set()
            if monitor is not None and monitor.ident is not None:
                try:
                    monitor.join()
                except Exception as exc:
                    raise WatcherWakeError("wake watchdog cleanup failed") from exc
            monitor_finished = True

        try:
            try:
                monitor = threading.Thread(target=enforce_limits, name="watcher-wake-deadline")
                monitor.start()
            except Exception as exc:
                raise WatcherWakeError("wake watchdog did not start") from exc
            while True:
                if interruptions:
                    raise interruptions[0]
                if stop_requested():
                    raise WatcherWakeError("wake command cancelled")
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    stdout, stderr = process.communicate(
                        timeout=min(
                            remaining,
                            max(0.001, renewal_due_in()),
                            1.0 if should_stop is not None else remaining,
                        ),
                    )
                    finish_monitor()
                    if interruptions:
                        raise interruptions[0]
                    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    if monotonic() >= deadline:
                        raise
                    if renewal_due_in() <= 0:
                        heartbeat()
                        if heartbeat_due_in is None:
                            next_heartbeat = monotonic() + interval()
        except BaseException as exc:
            primary_failure = exc
            # Keep the original exception: the supervisor uses session/authority
            # failures to request rebootstrap. killpg covers this process group;
            # detached descendants require a separate containment mechanism.
            _cleanup_attempt("watchdog_stop_request", monitor_done.set)
            signal_for_cleanup()
            _cleanup_attempt("drain", lambda: process.communicate(timeout=5))
            for name in ("stdin", "stdout", "stderr"):
                stream = getattr(process, name)
                if stream is not None:
                    _cleanup_attempt(f"close_{name}", stream.close)
            _cleanup_attempt("reap", lambda: process.wait(timeout=5))
            raise
        finally:
            if primary_failure is not None:
                _cleanup_attempt("watchdog_join", finish_monitor)
            else:
                finish_monitor()


def _build_runtime(
    environment: Mapping[str, str],
    *,
    backend: RemoteCoordinationBackend | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> _WatcherRuntime:
    """Construct the authenticated watcher and its poll cadence."""

    project_id = _required_string(environment, PROJECT_ID_ENV)
    assignment_mode = environment.get("AGENTIC_WATCHER_ASSIGNMENT_DELIVERY", "false")
    if assignment_mode not in {"true", "false"}:
        raise WatcherConfigurationError("AGENTIC_WATCHER_ASSIGNMENT_DELIVERY must be true or false")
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
    wake_argv = _wake_command(environment)
    owns_backend = backend is None
    if backend is None:
        governance_url = _required_string(environment, GOVERNANCE_URL_ENV)
        token_path = Path(_required_string(environment, GOVERNANCE_TOKEN_FILE_ENV))
        backend = RemoteCoordinationBackend(
            governance_url,
            CredentialFileProvider(token_path, environment=environment).get_credential,
        )
    try:
        lease = _SessionLease(backend, environment)
        features = backend.capabilities().get("features", {})
        if not isinstance(features, Mapping) or features.get("session_binding_receipts") is not True:
            raise WatcherConfigurationError("service does not support bound session heartbeat receipts")
        if assignment_mode == "true" and features.get("assignment_delivery") is not True:
            raise WatcherConfigurationError("service does not support assignment delivery")
        lease.bootstrap()
        wake = command_wake_handler(
            wake_argv,
            timeout_seconds=wake_timeout,
            heartbeat=lease.renew,
            heartbeat_interval=lambda: lease.interval,
            heartbeat_due_in=lease.seconds_until_renewal,
            should_stop=should_stop,
        )
        watcher = DurableRuntimeWatcher(
            _RenewingDeliveryClient(lease, assignment_delivery=assignment_mode == "true"),
            project_id=project_id,
            journal_root=journal_root,
            wake=wake,
            safety_critical=True,
        )
        return _WatcherRuntime(watcher, poll_seconds, lease)
    except BaseException:
        if owns_backend:
            backend.close()
        raise


def build_watcher(
    environment: Mapping[str, str],
    *,
    backend: RemoteCoordinationBackend | None = None,
) -> tuple[DurableRuntimeWatcher, int]:
    """Construct a watcher with due-based renewal and fresh pre-wake checks."""

    runtime = _build_runtime(environment, backend=backend)
    return runtime.watcher, runtime.poll_seconds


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

    failures = (
        DeliveryError,
        WatcherWakeError,
        WatcherSessionError,
        RemoteCoordinationError,
        OSError,
    )
    stopping = should_stop or (lambda: False)
    try:
        runtime = _build_runtime(environment, backend=backend, should_stop=stopping)
    except (WatcherConfigurationError, *failures) as exc:
        _emit("watcher.startup_failed", {"error": type(exc).__name__})
        print(f"watcher startup failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        return 2
    try:
        return _supervise_runtime(runtime, sleep=sleep, stopping=stopping, failures=failures)
    finally:
        if backend is None:
            runtime.lease.backend.close()


def _supervise_runtime(
    runtime: _WatcherRuntime,
    *,
    sleep: Callable[[float], None],
    stopping: Callable[[], bool],
    failures: tuple[type[Exception], ...],
) -> int:
    watcher, poll_seconds, lease = runtime.watcher, runtime.poll_seconds, runtime.lease
    consecutive_failures = 0
    needs_bootstrap = False

    def failed(exc: Exception) -> bool:
        nonlocal consecutive_failures, needs_bootstrap
        consecutive_failures += 1
        if isinstance(exc, (WatcherSessionError, RemoteCoordinationError)):
            needs_bootstrap = True
        _emit(
            "watcher.poll_failed", {"failures": consecutive_failures, "error": type(exc).__name__}
        )
        # Service error bodies and credential-provider details do not belong in logs.
        print(f"watcher operation failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        if consecutive_failures >= 10:
            _emit("watcher.giving_up", {"failures": consecutive_failures})
            return True
        return False

    _emit("watcher.started", {"poll_seconds": poll_seconds})
    while not stopping():
        try:
            if needs_bootstrap:
                # The provider is consulted by each request. A newly provisioned
                # bearer can start its fresh session; an old expired/stopped
                # session remains denied and never reactivates itself.
                lease.bootstrap()
                needs_bootstrap = False
            acknowledged = watcher.poll_once()
            consecutive_failures = 0
            if acknowledged:
                _emit("watcher.acknowledged", {"count": acknowledged})
        except failures as exc:
            if failed(exc):
                return 1
        backoff = min(poll_seconds * (2 ** min(consecutive_failures, 3)), 300)
        try:
            if needs_bootstrap:
                # No valid lease to renew. Wait for transport recovery or a
                # provisioned credential update without a hot retry loop.
                if not stopping():
                    sleep(min(backoff, MAX_HEARTBEAT_SECONDS))
            else:
                lease.idle(backoff if consecutive_failures else poll_seconds, sleep, stopping)
        except failures as exc:
            if failed(exc):
                return 1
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
    except (
        WatcherConfigurationError,
        WatcherSessionError,
        RemoteCoordinationError,
        DeliveryError,
        ValueError,
        OSError,
    ) as exc:
        print(f"pilot watcher startup failed: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
