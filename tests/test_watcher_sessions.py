"""Session renewal and restart through the real HTTP contract and process runner."""

from __future__ import annotations

from datetime import timedelta
import json
import os
import signal
import subprocess
from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest

from agentic_task.auth import CredentialIssuer, CredentialVerifier
from agentic_task.pilot_watcher import (
    WatcherConfigurationError,
    WatcherSessionError,
    WatcherWakeError,
    _SessionLease,
    build_watcher,
    command_wake_handler,
    run_supervisor,
)
from agentic_task.remote import BearerCredential, RemoteAPIError, RemoteCoordinationBackend
from agentic_task.service import CoordinationASGIApp
from tests.test_delivery import ASGITransport, Clock, PROJECT, REMOTE, governance_backend
from tests.test_pilot_watcher import DELIVERY, FakeBackend, environment


@pytest.fixture
def remote_runtime(tmp_path: Path) -> Any:
    clock = Clock()
    backend, identities = governance_backend(clock)
    identity = identities["receiver"]
    key = b"watcher-session-service-test-key-0000000000"
    binding = {
        "organization_id": "pilot-org",
        "project_id": PROJECT,
        "canonical_remote": REMOTE,
        "git_host_repository_id": "1000000001",
        "service_identity": "governance-test-service",
        "target_branch": "main",
        "policy_version": "1",
        "policy_commit": "a" * 40,
        "policy_hash": "e" * 64,
    }

    def policy() -> dict[str, Any]:
        return {
            **binding,
            "active": True,
            "protected_branch_verified": True,
            "registration_matches": True,
            "verified_at": int(clock().timestamp()),
            "expires_at": int(clock().timestamp()) + 300,
        }

    credentials = {}

    def provision(session_id: str) -> None:
        # Test-only operator issuance. The watcher has no signing key and
        # cannot perform production credential rotation itself.
        credentials["token"] = CredentialIssuer(key, clock=lambda: clock().timestamp()).issue(
            organization_id="pilot-org",
            project_id=PROJECT,
            human_principal_id="human-receiver",
            agent_principal_id=identity.principal_id,
            delegation_root_id=identity.delegation_root_id,
            session_id=session_id,
            roles=["correctness"],
            credential_id=identity.credential_id,
            ttl_seconds=3600,
        )
        credentials["expires"] = clock().timestamp() + 3600

    provision(identity.session_id)
    app = CoordinationASGIApp(
        backend,
        CredentialVerifier(key, clock=lambda: clock().timestamp()),
        organization_id="pilot-org",
        project_id=PROJECT,
        policy_binding=binding,
        policy_evidence_resolver=policy,
        clock=lambda: clock().timestamp(),
    )
    remote = RemoteCoordinationBackend(
        "https://coordination.example",
        lambda: BearerCredential(credentials["token"], credentials["expires"]),
        transport=ASGITransport(app),
        clock=lambda: clock().timestamp(),
    )
    env = environment(
        tmp_path,
        AGENTIC_WATCHER_CLONE_ID="clone-receiver",
        AGENTIC_WATCHER_ROLE="correctness",
        AGENTIC_WATCHER_MODEL=identity.model,
    )
    return clock, backend, remote, env, identity, provision


def test_restart_reuses_only_a_matching_live_session(remote_runtime: Any) -> None:
    _, backend, remote, env, identity, _ = remote_runtime
    original = set(backend.export_state()["coordination"]["sessions"])
    for _ in range(2):
        watcher, _ = build_watcher(env, backend=remote)
        assert watcher.poll_once() == 0
    assert set(backend.export_state()["coordination"]["sessions"]) == original
    assert (
        backend.capabilities()["features"]["live_watcher_sessions"][0]["session_id"]
        == identity.session_id
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("AGENTIC_WATCHER_CLONE_ID", "another-clone"),
        ("AGENTIC_WATCHER_WORKTREE_ID", "another-worktree"),
        ("AGENTIC_WATCHER_MODEL", "another-model"),
        ("AGENTIC_WATCHER_RUNTIME", "codex"),
        ("AGENTIC_WATCHER_ROLE", "monitor"),
    ],
)
def test_restart_cannot_adopt_another_binding(remote_runtime: Any, field: str, value: str) -> None:
    _, backend, remote, env, identity, _ = remote_runtime
    before = backend.export_state()["coordination"]["sessions"][identity.session_id]
    with pytest.raises(RemoteAPIError):
        build_watcher({**env, field: value}, backend=remote)
    assert backend.export_state()["coordination"]["sessions"][identity.session_id] == before


def test_idle_polling_survives_six_session_ttls_through_asgi(
    remote_runtime: Any, monkeypatch: Any,
) -> None:
    clock, backend, remote, env, identity, _ = remote_runtime
    started = clock()
    monkeypatch.setattr(
        "agentic_task.pilot_watcher.monotonic", lambda: (clock() - started).total_seconds(),
    )
    waits = []

    def sleep(seconds: float) -> None:
        assert 0 < seconds <= 60
        waits.append(seconds)
        clock.advance(seconds)

    assert (
        run_supervisor(
            {**env, "AGENTIC_WATCHER_POLL_SECONDS": "300"},
            backend=remote,
            sleep=sleep,
            should_stop=lambda: (clock() - started).total_seconds() >= 1800,
        )
        == 0
    )
    session = backend.export_state()["coordination"]["sessions"][identity.session_id]
    assert session["status"] == "active"
    assert len(waits) >= 30
    assert remote.heartbeat({})["ok"]


@pytest.mark.parametrize("stopped", [False, True])
def test_expired_or_stopped_session_requires_a_provisioned_replacement(
    remote_runtime: Any,
    stopped: bool,
) -> None:
    clock, backend, remote, env, identity, provision = remote_runtime
    if stopped:
        assert remote.stop_session({})["ok"]
    else:
        clock.advance(301)
    assert run_supervisor(env, backend=remote, sleep=lambda _: None) == 2
    old_session = dict(backend.export_state()["coordination"]["sessions"][identity.session_id])
    provision("session-receiver-replacement")
    watcher, _ = build_watcher(env, backend=remote)
    assert watcher.poll_once() == 0
    assert backend.export_state()["coordination"]["sessions"][identity.session_id] == old_session
    assert (
        backend.capabilities()["features"]["live_watcher_sessions"][0]["session_id"]
        == "session-receiver-replacement"
    )


def test_supervisor_recovers_after_sleep_and_provisioned_credential_update(
    remote_runtime: Any, monkeypatch: Any,
) -> None:
    clock, backend, remote, env, _, provision = remote_runtime
    started = clock()
    monkeypatch.setattr(
        "agentic_task.pilot_watcher.monotonic", lambda: (clock() - started).total_seconds(),
    )
    sleeps = 0

    def sleep(seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            clock.advance(301)  # Host slept past the current session lease.
        elif sleeps == 2:
            provision("session-after-host-sleep")
        else:
            clock.advance(seconds)

    assert (
        run_supervisor(
            env,
            backend=remote,
            sleep=sleep,
            should_stop=lambda: sleeps >= 3,
        )
        == 0
    )
    assert any(
        item["session_id"] == "session-after-host-sleep"
        for item in backend.capabilities()["features"]["live_watcher_sessions"]
    )


def test_long_wake_renews_without_restarting_the_command(tmp_path: Path) -> None:
    calls = []
    output = tmp_path / "effect"
    wake = command_wake_handler(
        [
            sys.executable,
            "-c",
            "import pathlib,sys,time; time.sleep(.2); pathlib.Path(sys.argv[1]).write_text('once')",
            str(output),
        ],
        timeout_seconds=2,
        heartbeat=lambda: calls.append(time.monotonic()),
        heartbeat_interval=lambda: 0.03,
    )
    wake(DELIVERY)
    assert len(calls) >= 3
    assert output.read_text() == "once"


@pytest.mark.parametrize("cancel", [False, True])
def test_stalled_renewal_cannot_suspend_command_deadline_or_cancellation(
    tmp_path: Path, cancel: bool
) -> None:
    pid_file = tmp_path / "wake.pid"
    effect_file = tmp_path / "late-effect"
    stopping = threading.Event()
    calls = 0

    def heartbeat() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            if cancel:
                started_by = time.monotonic() + 5
                while not pid_file.exists() and time.monotonic() < started_by:
                    time.sleep(0.01)
                assert pid_file.exists(), "wake command did not start"
                stopping.set()
            time.sleep(1.5)  # Longer than the timeout; the command must not continue.

    script = (
        "import os,pathlib,sys,time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
        "time.sleep(1.2); pathlib.Path(sys.argv[2]).write_text('too late')"
    )
    wake = command_wake_handler(
        [sys.executable, "-c", script, str(pid_file), str(effect_file)],
        timeout_seconds=30 if cancel else 1,
        heartbeat=heartbeat,
        heartbeat_interval=lambda: 0.1,
        should_stop=stopping.is_set,
    )
    with pytest.raises(WatcherWakeError):
        wake(DELIVERY)
    assert calls == 2
    assert not effect_file.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
    assert not any(thread.name == "watcher-wake-deadline" for thread in threading.enumerate())


def test_renewal_failure_kills_long_wake_and_leaves_delivery_unacknowledged(tmp_path: Path) -> None:
    class RevokedDuringWake(FakeBackend):
        def _lease(self) -> dict[str, Any]:
            result = super()._lease()
            from datetime import datetime

            result["expires_at"] = (
                datetime.fromisoformat(result["server_time"]) + timedelta(seconds=0.6)
            ).isoformat()
            return result

        def heartbeat(self, request):
            if len(self.heartbeats) == 2:
                started_by = time.monotonic() + 5
                while not pid_file.exists() and time.monotonic() < started_by:
                    time.sleep(0.01)
                assert pid_file.exists(), "wake command did not start"
                raise RemoteAPIError(
                    "credential_revoked", "private-response-body", request_id=None, status=401
                )
            return super().heartbeat(request)

    backend = RevokedDuringWake([dict(DELIVERY)])
    pid_file = tmp_path / "wake.pid"
    script = "import os,pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
    env = environment(
        tmp_path,
        AGENTIC_WATCHER_WAKE_COMMAND_JSON=json.dumps([sys.executable, "-c", script, str(pid_file)]),
    )
    watcher, _ = build_watcher(env, backend=backend)
    with pytest.raises(RemoteAPIError, match="private-response-body"):
        watcher.poll_once()
    assert backend.acknowledged == []
    assert not (tmp_path / "journal" / "delivery-1.handled.json").exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_sigterm_stops_active_wake_without_acknowledgement(tmp_path: Path) -> None:
    pid_file = tmp_path / "wake.pid"
    result_file = tmp_path / "result.json"
    script = r"""
import json, pathlib, signal, sys
from agentic_task.pilot_watcher import run_supervisor
from tests.test_pilot_watcher import FakeBackend, DELIVERY, environment
root = pathlib.Path(sys.argv[1])
backend = FakeBackend([dict(DELIVERY)])
stopping = False
def stop(*_):
    global stopping
    stopping = True
signal.signal(signal.SIGTERM, stop)
wake = "import os,pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
env = environment(root, AGENTIC_WATCHER_WAKE_COMMAND_JSON=json.dumps([sys.executable, '-c', wake, str(root / 'wake.pid')]))
code = run_supervisor(env, backend=backend, should_stop=lambda: stopping)
(root / 'result.json').write_text(json.dumps({'exit_code': code, 'acks': backend.acknowledged}))
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while not pid_file.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        if process.poll() is not None:
            stdout, stderr = process.communicate(timeout=5)
            pytest.fail(f"supervisor exited before wake: {stdout!r} {stderr!r}")
        assert pid_file.exists(), "wake command did not start"
        process.terminate()
        process.communicate(timeout=5)
        assert process.returncode == 0
        assert json.loads(result_file.read_text()) == {"exit_code": 0, "acks": []}
        assert not (tmp_path / "journal" / "delivery-1.handled.json").exists()
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
        if pid_file.exists():
            try:
                os.killpg(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_remote_failure_is_bounded_and_its_body_is_not_logged(tmp_path: Path, capsys) -> None:
    class Broken(FakeBackend):
        def read_deliveries(self, request):
            raise RemoteAPIError("session_expired", "do-not-log-this", request_id=None, status=401)

    assert run_supervisor(environment(tmp_path), backend=Broken(), sleep=lambda _: None) == 1
    output = capsys.readouterr()
    assert "watcher.giving_up" in output.out
    assert "do-not-log-this" not in output.out + output.err


def test_old_server_without_bound_heartbeat_is_rejected(tmp_path: Path) -> None:
    class OldServer(FakeBackend):
        def capabilities(self):
            return {"features": {}}

    backend = OldServer()
    with pytest.raises(WatcherConfigurationError, match="bound session heartbeat"):
        build_watcher(environment(tmp_path), backend=backend)
    assert backend.sessions == []


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("startup_failure", [False, True])
def test_supervisor_closes_only_its_owned_backend(
    tmp_path: Path, monkeypatch: Any, injected: bool, startup_failure: bool,
) -> None:
    class ClosingBackend(FakeBackend):
        closed = 0

        def capabilities(self) -> Any:
            if startup_failure:
                raise RemoteAPIError("unavailable", "private", request_id=None, status=503)
            return super().capabilities()

        def close(self) -> None:
            self.closed += 1

    backend = ClosingBackend()
    monkeypatch.setattr("agentic_task.pilot_watcher.RemoteCoordinationBackend", lambda *a, **k: backend)
    env = environment(
        tmp_path, AGENTIC_GOVERNANCE_URL="https://service.example",
        AGENTIC_GOVERNANCE_TOKEN_FILE=str(tmp_path / "test-token"),
    )
    result = run_supervisor(env, backend=backend if injected else None, should_stop=lambda: True)
    assert result == (2 if startup_failure else 0)
    assert backend.closed == (0 if injected else 1)


@pytest.mark.parametrize(
    "value", [None, "not-a-time", "2026-01-01T00:00:00", "0001-01-01T00:00:00+01:00"]
)
def test_malformed_session_lease_is_rejected(tmp_path: Path, value: Any) -> None:
    backend = FakeBackend()
    lease = _SessionLease(backend, environment(tmp_path))
    response = backend._lease()
    response["expires_at"] = value
    with pytest.raises(WatcherSessionError):
        lease._read_lease(response)
